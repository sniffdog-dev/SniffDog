"""Scheduling: why pods stay Pending, what blocks their creation, who gets evicted, and the autoscaler that should help.

The scheduler explains itself twice, in the PodScheduled condition and in FailedScheduling events; this reads the
condition first. Events live about an hour, so what they say is recent by construction.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from functools import lru_cache

from .base import (Finding, Snapshot, check, condition, event_time, events_about, meta, name, namespace, ready, spec,
                   status)
from .nodes import _age, _cut, _owner, _plural, dur, pod_requests, quantity

_NEW = 5 * 60  # a pod younger than this has not had a fair chance yet
_PROD = re.compile(r"(^|[-_.])(prod|production|prd|live)($|[-_.])", re.I)


# ── reading what the scheduler said ──────────────────────────────────────────

def _fmt(resource: str, value: float) -> str:
    if resource == "cpu":
        return f"{int(round(value * 1000))}m" if value < 1 else f"{value:g}"
    if resource in ("memory", "ephemeral-storage") or resource.startswith("hugepages"):
        return f"{value / 2**30:g}Gi" if value >= 2**30 else f"{value / 2**20:g}Mi"
    return f"{value:g}"


def _pod_events(snap: Snapshot, *reasons: str, within: float = 3600) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in events_about(snap, kind="Pod", reasons=reasons, within=within):
        about = e.get("involvedObject") or e.get("regarding") or {}
        out[(about.get("namespace") or "", about.get("name") or "")].append(e)
    return out


def _unscheduled(p: dict) -> bool:
    return (not spec(p).get("nodeName") and status(p).get("phase") == "Pending" and not meta(p).get("deletionTimestamp")
            and not spec(p).get("schedulingGates"))


def _placeholder(p: dict) -> bool:
    """Overprovisioning pods run at a priority below zero so that real work evicts them: Pending is their job."""
    return (spec(p).get("priority") or 0) < 0


def _key(p: dict) -> str:
    return f"{namespace(p)}/pod/{name(p)}"


def _stuck(snap: Snapshot) -> list[tuple[dict, str]]:
    """Pods the scheduler has refused for a while, with what it said. Gated, placeholder and brand new pods are not
    stuck."""
    failed: dict | None = None
    out = []
    for p in snap.get("pods"):
        c = condition(p, "PodScheduled")
        if not _unscheduled(p) or c.get("status") != "False" or c.get("reason") == "SchedulingGated":
            continue
        age = _age(snap, p)
        if age is None or age < _NEW or _placeholder(p):
            continue
        msg = c.get("message")
        if not msg:
            failed = _pod_events(snap, "FailedScheduling") if failed is None else failed
            msg = next((e.get("message") or "" for e in failed.get((namespace(p), name(p)), [])), "")
        out.append((p, msg))
    return out


_CAPACITY_WORDS = {"cpu": "CPU", "memory": "memory", "ephemeral-storage": "ephemeral storage"}


def _clauses(message: str) -> list[tuple[int, str]]:
    m = re.search(r"nodes are available:\s*(.*)", message or "", re.S)
    if not m:
        return []
    body = re.split(r"\.\s+preemption:", m.group(1))[0].strip().rstrip(".")
    out = []
    for part in re.split(r",\s*(?=\d+\s)", body):
        c = re.match(r"(\d+)\s+(.*)", part.strip(), re.S)
        if c:
            out.append((int(c.group(1)), c.group(2).strip()))
    return out


def _kind(text: str) -> tuple[str, str]:
    """(cause kind, detail) of one clause of the scheduler's message."""
    t = text.lower()
    if t.startswith("insufficient"):
        res = text.split(None, 1)[1].strip() if " " in text else "resources"
        return ("capacity", res)
    if "too many pods" in t:
        return "pods", ""
    if "volume node affinity" in t or "volume zone" in t or "persistentvolume's node affinity" in t:
        return "volume_zone", ""
    if "max volume count" in t or "exceed max volume" in t:
        return "volume_limit", ""
    if "untolerated taint" in t or "had taint" in t or "taints that the pod didn't tolerate" in t:
        return "taint", (re.search(r"\{[^}]*\}", text) or re.search(r"$", text)).group(0)
    if "topology spread" in t:
        return "spread", ""
    if "anti-affinity" in t or "pod affinity" in t:
        return "antiaffinity", ""
    if "free ports" in t:
        return "ports", ""
    if "node affinity" in t or "node selector" in t:
        return "selector", ""
    if "were unschedulable" in t or "was unschedulable" in t:
        return "cordoned", ""
    if "no preemption victims" in t or "preemption is not helpful" in t:
        return "ignore", ""
    if "persistent volume" in t or "persistentvolumeclaim" in t:
        return "storage", ""
    return "other", text


_BLOCKING = ("spread", "antiaffinity", "ports", "volume_zone", "pods", "volume_limit", "capacity")
_EXCLUDING = ("selector", "taint", "cordoned")


@lru_cache(maxsize=4096)
def _diagnose(message: str) -> tuple[str, frozenset[str]]:
    """The one cause that explains a pending pod, and its details. Nodes ruled out by selector, taint or cordon are
    the background; what the remaining nodes failed on is the cause, so a shortage beats a control-plane taint. A
    "down:N" detail says how many of the counted nodes carry a not-ready or unreachable taint."""
    t = (message or "").lower()
    if not _clauses(message):
        if "unbound" in t or "persistentvolumeclaim" in t or "persistent volume" in t:
            return "storage", frozenset()
        return "other", frozenset({_cut(message) or "no reason was given"})
    totals: dict[str, int] = Counter()
    details: dict[str, set[str]] = defaultdict(set)
    down = 0
    for n, text in _clauses(message):
        kind, detail = _kind(text)
        if kind == "ignore":
            continue
        totals[kind] += n
        if detail:
            details[kind].add(detail)
        if kind == "taint" and re.search(r"not-ready|unreachable", text):
            down += n
    if totals.get("storage") and not any(totals.get(k) for k in _BLOCKING):
        return "storage", frozenset()
    for pool in (_BLOCKING, _EXCLUDING):
        present = [k for k in pool if totals.get(k)]
        if present:
            if pool is _BLOCKING and "capacity" in present:
                top = max(present, key=lambda k: (totals[k], -_BLOCKING.index(k)))
                if top != "capacity" and totals[top] > totals["capacity"]:
                    return top, frozenset(details[top])
                return "capacity", frozenset(details["capacity"] | ({f"down:{down}"} if down else set()))
            top = max(present, key=lambda k: (totals[k], -pool.index(k)))
            return top, frozenset(details[top])
    return "other", frozenset(details.get("other") or {_cut(message)})


# ── the autoscaler, shared by two checks ─────────────────────────────────────

_FAILURE_EVENTS = ("ScaleUpFailed", "FailedToScaleUpGroup", "FailedScaleUp")
_SUCCESS_EVENTS = ("TriggeredScaleUp", "ScaledUpGroup")
_CLOUD = (
    ("ip", r"IP space .{0,300}exhausted|IP_SPACE_EXHAUSTED|InsufficientFreeAddresses|free (IP )?address|"
           r"no (free|available) IP|out of IP|IP address(es)? .{0,40}(exhaust|run out)"),
    ("quota", r"quota|VcpuLimitExceeded|InstanceLimitExceeded|MaxSpotInstanceCountExceeded|LimitExceeded"),
    ("capacity", r"RESOURCE_POOL_EXHAUSTED|InsufficientInstanceCapacity|InsufficientCapacity|out of capacity|"
                 r"not enough (capacity|resources)|does not have enough resources|stockout|SKU.{0,20}not available|"
                 r"AllocationFailed|OverconstrainedAllocationRequest|capacity"),
    ("permission", r"UnauthorizedOperation|AccessDenied|not authorized|PERMISSION_DENIED|Forbidden|\b403\b"),
)
_SCALE_TEXT = {
    "ip": ("the subnet has no free IP addresses",
           "Creating the node failed because the subnet's address space is exhausted; nodes reserve a block of pod "
           "addresses each, so a range that looks large can run out sooner than the node count suggests.",
           "Free address space: lower the maximum pods per node on pools that do not need many, or add or enlarge the "
           "subnet's range; then the autoscaler retries on its own."),
    "quota": ("the cloud quota is used up",
              "The cloud refused to create the machine because an account or regional quota is used up.",
              "Request a quota increase for the resource and region the error names, or free unused instances."),
    "capacity": ("the cloud has no capacity for the machines it asked for",
                 "The cloud had no capacity for that machine type in that zone right now.",
                 "Allow more instance types or zones for the node group (or NodePool) so it can pick one that is "
                 "available."),
    "permission": ("the cloud denied the request (permissions)",
                   "The cloud rejected the autoscaler's call as not allowed.",
                   "Check the autoscaler's cloud role or credentials for the permission named in the error."),
    "limit": ("its node group is already at its maximum size",
              "The autoscaler says the node group has reached its configured maximum, so it will not add more nodes.",
              "Raise the node group's maximum size, or lower what the pods ask for."),
    "backoff": ("its node group is in backoff after a failed scale-up",
                "The autoscaler tried to add nodes to the group, failed, and now waits before trying that group again "
                "(a few minutes at first, up to half an hour). The failure itself is the ScaleUpFailed event.",
                "Find the ScaleUpFailed event (kubectl -n kube-system describe configmap cluster-autoscaler-status) "
                "and fix what it names; the backoff then expires."),
    "nogroup": ("no node group it manages could host them",
                "The autoscaler checked its node groups and none could run these pods (selector, taint, affinity or "
                "size), so adding nodes would not help.",
                "Make a node group that fits them (labels, taints, machine size), or change what the pods ask for."),
    "nodepool_limit": ("the NodePool's limits are reached",
                       "Karpenter reports that every instance type it could use would exceed the NodePool's limits.",
                       "Raise the NodePool's spec.limits, or make room by removing workloads."),
    "launch": ("Karpenter's nodes are not launching",
               "Karpenter created NodeClaims that the cloud never launched.",
               "Read the NodeClaim's Launched message and fix the cause it names (kubectl describe nodeclaim)."),
    "register": ("Karpenter launched nodes that never joined the cluster",
                 "The machines were created but did not register as nodes. Likely their bootstrap failed: node role or "
                 "access entry, security group, or no route to the API server.",
                 "Check the instance's boot log and its role and network access to the API server."),
}


def _classify_cloud(text: str) -> str:
    return next((k for k, rx in _CLOUD if re.search(rx, text or "", re.I)), "")


def _scaling_up(snap: Snapshot, p: dict, started: dict) -> bool:
    """The autoscaler is already adding a node for this pod: Pending is normal for a few minutes."""
    return any(snap.now - event_time(e) < 10 * 60 for e in started.get((namespace(p), name(p)), []))


def _autoscaler_problems(snap: Snapshot) -> list[dict]:
    """Ways the autoscaler or Karpenter fails to add nodes right now, one entry per cause."""
    waiting = {(namespace(p), name(p)): m for p, m in _stuck(snap) if _diagnose(m)[0] != "storage"}
    grows = {k for k, m in waiting.items() if _diagnose(m)[0] in ("capacity", "pods", "volume_limit")}
    out: dict[tuple[str, str], dict] = {}

    def add(key, via, evidence, pods, since=None):
        d = out.setdefault((via, key), {"key": key, "via": via, "evidence": [], "pods": set(), "since": None})
        d["evidence"] += [e for e in evidence if e not in d["evidence"]]
        d["pods"] |= set(pods)
        if since:
            d["since"] = min(d["since"] or since, since)

    fails = events_about(snap, reasons=_FAILURE_EVENTS, within=1800)
    wins = [event_time(e) for e in events_about(snap, reasons=_SUCCESS_EVENTS, within=1800)]
    if fails and not (wins and max(wins) > max(event_time(e) for e in fails)):
        for e in fails:
            msg = e.get("message") or ""
            add(_classify_cloud(msg) or "other", "autoscaler", [_cut(msg.split("source errors:", 1)[-1].strip())],
                grows, event_time(e))
    seen = _pod_events(snap, "NotTriggerScaleUp", "TriggeredScaleUp", "FailedScheduling", within=1800)
    for pod_key in waiting:
        mine = seen.get(pod_key) or []  # newest first
        if pod_key not in grows:
            continue  # a taint or selector the scheduler already named is the better finding
        verdict = next((e for e in mine if e.get("reason") in ("NotTriggerScaleUp", "TriggeredScaleUp")), None)
        if verdict and verdict.get("reason") == "NotTriggerScaleUp" and verdict.get("message"):
            msg = verdict["message"]
            key = ("backoff" if "in backoff after failed scale-up" in msg
                   else "limit" if "max node group size reached" in msg else "nogroup")
            add(key, "autoscaler", [f"{pod_key[0]}/{pod_key[1]}: {_cut(msg)}"], [pod_key], event_time(verdict))
        latest = next((e for e in mine if e.get("reason") == "FailedScheduling"), None)
        if latest and re.search(r"exceeds? limits for nodepool", latest.get("message") or ""):
            add("nodepool_limit", "karpenter", [f"{pod_key[0]}/{pod_key[1]}: {_cut(latest['message'])}"], [pod_key],
                event_time(latest))
    for c in snap.get("nodeclaims"):
        age = _age(snap, c)
        if age is None or age < 10 * 60 or meta(c).get("deletionTimestamp"):
            continue
        launched, registered = condition(c, "Launched"), condition(c, "Registered")
        # Karpenter writes Unknown, with a reason, when a launch or a registration fails or has not happened yet
        if launched.get("status") in ("False", "Unknown"):
            text = f"{launched.get('reason') or ''} {launched.get('message') or ''}"
            add(_classify_cloud(text) or "launch", "karpenter",
                [_cut(f"{name(c)}: Launched={launched.get('status')} ({launched.get('reason')}): "
                      f"{launched.get('message')}")], grows, snap.now - age)
        elif launched.get("status") == "True" and registered.get("status") in ("False", "Unknown"):
            add("register", "karpenter", [f"{name(c)}: launched {dur(age)} ago, not registered as a node"], grows,
                snap.now - age)
    return list(out.values())


@check("scheduling", needs=("events", "pods"), rank=30)
def sched_autoscaler_stuck(snap: Snapshot):
    """The cluster autoscaler or Karpenter cannot add nodes: IP space, quota, cloud capacity, limits or bootstrap."""
    for d in sorted(_autoscaler_problems(snap), key=lambda d: (d["via"], d["key"])):
        key, n = d["key"], len(d["pods"])
        who = "Karpenter" if d["via"] == "karpenter" else "The cluster autoscaler"
        if key == "other":
            title = f"{who} failed to add nodes"
            cause = "A scale-up failure was reported that does not match a known cloud cause; the message is below."
            step = "Read the autoscaler's own log for the full error (kubectl -n kube-system logs deploy/...)."
        else:
            tail, cause, step = _SCALE_TEXT[key]
            wont = f"{who} won't add nodes for {_plural(n, 'pod')}: {tail}"
            title = {"limit": wont, "nogroup": wont, "backoff": wont,
                     "register": tail[0].upper() + tail[1:]}.get(key, f"{who} can't add nodes: {tail}")
        yield Finding("sched_autoscaler_stuck", "scheduling", "broken" if n else "at_risk",
                      f"autoscaler/{d['via']}/{key}", title,
                      cause + (f" {_plural(n, 'pod')} {'is' if n == 1 else 'are'} waiting for them." if n else ""),
                      step, "kubectl get pods -A --field-selector=status.phase=Pending", d["evidence"][:5],
                      since=d["since"], affects=n, covers={f"{ns}/pod/{pod}" for ns, pod in d["pods"]})


# ── pending pods ─────────────────────────────────────────────────────────────

def _largest(snap: Snapshot) -> dict[str, tuple[float, str]]:
    """The most of each resource any one node can offer, and which node: computed once per check. Empty when there are
    no nodes to judge by, or Karpenter, which can launch a bigger machine."""
    if not snap.get("nodes") or snap.get("nodepools"):
        return {}
    best: dict[str, tuple[float, str]] = {}
    for n in snap.get("nodes"):
        for k, v in (status(n).get("allocatable") or {}).items():
            q = quantity(v) or 0.0
            if q > best.get(k, (0.0, ""))[0]:
                best[k] = (q, name(n))
    return best


def _too_large(p: dict, largest: dict[str, tuple[float, str]]) -> list[tuple[str, float, float, str]]:
    """Resources the pod requests more of than any single node has: (resource, request, biggest, node)."""
    if not largest:
        return []
    keys = set()
    for c in (spec(p).get("containers") or []) + (spec(p).get("initContainers") or []):
        keys |= set(((c.get("resources") or {}).get("requests") or {}))
    out = []
    for k in sorted(keys):
        if k not in ("cpu", "memory", "ephemeral-storage") and "/" not in k and not k.startswith("hugepages"):
            continue
        want = pod_requests(p, k)
        best, where = largest.get(k, (0.0, ""))
        if want > best:
            out.append((k, want, best, where))
    return out


def _ready_owners(snap: Snapshot) -> Counter:
    """How many ready pods each controller has, so a pending pod's ready siblings are found without a search."""
    return Counter((namespace(p), *_owner(p)) for p in snap.get("pods") if _owner(p)[1] and ready(p))


def _resources_text(details: set[str]) -> str:
    words = sorted(_CAPACITY_WORDS.get(d, d) for d in details if not d.startswith("down:")) or ["resources"]
    return " and ".join(words) if len(words) < 3 else ", ".join(words[:-1]) + " and " + words[-1]


def _describe(kind: str, details: set[str], pods: list[dict], snap: Snapshot) -> tuple[str, str, str, str, list[str]]:
    """(what, cause, next step, command, extra evidence) for one group of pods stuck for the same reason."""
    cmd = "kubectl describe nodes"
    if kind == "capacity":
        down = max([int(d[5:]) for d in details if d.startswith("down:")] or [0])
        res = _resources_text(details)
        if down:
            return (f"{down} nodes are down and the rest have no {res} free",
                    f"{_plural(down, 'node')} the scheduler counted carry the not-ready or unreachable taint, so they "
                    "are gone, and the nodes left are too full: likely the shortage is the dead nodes.",
                    "Bring the down nodes back (see the node findings), then add capacity if it is still short.", cmd,
                    [])
        return (f"no node has enough {res} free",
                "The scheduler found every node it could use too full. Likely the cluster needs more nodes, or the "
                "pods request more than they need.",
                "Add capacity (or let the autoscaler), or lower the pods' requests; the 'Allocated resources' section "
                "of each node shows who holds the room.", cmd, [])
    if kind == "taint":
        taints = ", ".join(sorted(details)) or "a taint"
        nodes_down = any(re.search(r"not-ready|unreachable", t) for t in details)
        return (f"every node they could use has a taint they don't tolerate ({taints})",
                ("Those nodes are tainted because they are not ready or unreachable, so this is a node problem, not a "
                 "pod problem." if nodes_down else "The nodes carry a taint the pods have no toleration for."),
                ("Fix the unhealthy nodes (see the nodes findings)." if nodes_down else
                 "Add a toleration for the taint to the pods, or remove the taint from a node."), cmd, [])
    if kind == "selector":
        wants = sorted({f"{k}={v}" for p in pods for k, v in (spec(p).get("nodeSelector") or {}).items()})
        return ("their node affinity or nodeSelector matches no node",
                "No node carries the labels the pods require" + (f" ({', '.join(wants)})" if wants else "") + ".",
                "Fix the selector or affinity, or label a node with what the pods ask for.",
                "kubectl get nodes --show-labels", [f"nodeSelector: {w}" for w in wants[:2]])
    if kind == "spread":
        return ("their topology spread constraints can't be met",
                "A topologySpreadConstraint with whenUnsatisfiable: DoNotSchedule leaves no node that keeps the skew "
                "within bounds, often because a zone has no capacity or too few nodes.",
                "Add nodes in the short zone, raise maxSkew, or switch the constraint to ScheduleAnyway.", cmd, [])
    if kind == "antiaffinity":
        return ("their pod anti-affinity (or affinity) rules leave no node",
                "There are more replicas than nodes that satisfy the rule, or the affinity points at pods that are not "
                "there.",
                "Add nodes, lower the replica count, or relax the rule from required to preferred.", cmd, [])
    if kind == "ports":
        return ("every node already uses the host port they ask for",
                "The pods request a hostPort that another pod holds on each node, so only one fits per node.",
                "Stop using hostPort (use a Service), or run no more replicas than nodes.", cmd, [])
    if kind == "volume_zone":
        return ("their volume is in a zone with no node they can use",
                "A bound volume lives in one zone (volume node affinity) and no node there can take the pod: the zone "
                "is full, cordoned or has no nodes.",
                "Add capacity in the volume's zone; a zonal volume cannot follow the pod to another zone.",
                "kubectl get pv -o wide", [])
    if kind == "pods":
        return ("every node is at its maximum number of pods per node",
                "Each node has hit its pod limit (often 110), even though CPU and memory may be free.",
                "Add nodes, or raise the kubelet's maxPods if the node's network and address space allow it.", cmd, [])
    if kind == "volume_limit":
        return ("every node has reached its limit of attached volumes",
                "Nodes can only attach so many volumes (cloud and machine type dependent).",
                "Spread the volumes over more nodes or use a machine type that allows more attachments.", cmd, [])
    if kind == "cordoned":
        return ("every node they could use is cordoned",
                "The only candidate nodes are marked unschedulable.",
                "Uncordon a node (kubectl uncordon) or add one.", "kubectl get nodes", [])
    what = sorted(details)[0] if details else "the scheduler gave no reason"
    return (f"the scheduler said: {what}", "The scheduler's message did not match a known cause.",
            "Read the pod's events: the scheduler's message says what it wants.", "kubectl describe pod", [])


@check("scheduling", needs=("pods",), rank=40)
def sched_pods_pending(snap: Snapshot):
    """Pods the scheduler cannot place, grouped by the cause it gives (one finding per cause, not per pod)."""
    started = _pod_events(snap, "TriggeredScaleUp")
    covered = {f"{ns}/pod/{pod}" for d in _autoscaler_problems(snap) for ns, pod in d["pods"]}
    largest, siblings = _largest(snap), _ready_owners(snap)
    groups: dict[str, dict] = {}
    for p, msg in _stuck(snap):
        kind, details = _diagnose(msg)
        if kind == "storage" or _too_large(p, largest):
            continue  # a volume that will not bind is a storage finding; a request nothing can hold has its own
        if kind in ("capacity", "pods", "volume_limit") and (_key(p) in covered or _scaling_up(snap, p, started)):
            continue
        g = groups.setdefault(kind, {"pods": [], "details": set(), "msgs": []})
        g["pods"].append(p)
        g["details"] |= details
        g["msgs"].append(msg)
    for kind, g in sorted(groups.items(), key=lambda kv: -len(kv[1]["pods"])):
        pods = g["pods"]
        what, cause, step, cmd, extra = _describe(kind, g["details"], pods, snap)
        n = len(pods)
        names = [f"{namespace(p)}/{name(p)}" for p in pods]
        oldest = max(_age(snap, p) or 0 for p in pods)
        evidence = [_cut(g["msgs"][0])] if g["msgs"][0] else []
        evidence += extra
        evidence += [f"{x}: Pending for {dur(_age(snap, p) or 0)}" for x, p in list(zip(names, pods))[:3]]
        if n > 3:
            evidence.append(f"and {n - 3} more")
        spaces = sorted({namespace(p) for p in pods})
        sev = "at_risk" if all(siblings[(namespace(p), *_owner(p))] for p in pods) else "broken"
        yield Finding("sched_pods_pending", "scheduling", sev,
                      names[0] if n == 1 else f"{spaces[0] if len(spaces) == 1 else 'cluster'}/pods:{kind}",
                      f"{_plural(n, 'pod')} can't be scheduled: {what}", cause, step,
                      f"kubectl describe pod {name(pods[0])} -n {namespace(pods[0])}" if cmd == "kubectl describe pod"
                      else cmd,
                      evidence[:5], since=snap.now - oldest, affects=n, namespaces=spaces,
                      covers={_key(p) for p in pods})


@check("scheduling", needs=("pods", "nodes"), rank=20)
def sched_request_too_large(snap: Snapshot):
    """A pod that asks for more than any node has: it can never be scheduled, however long it waits."""
    largest = _largest(snap)
    for p, msg in _stuck(snap):
        big = _too_large(p, largest)
        if not big or _diagnose(msg)[0] == "storage":
            continue
        res, want, best, where = big[0]
        yield Finding("sched_request_too_large", "scheduling", "broken", f"{namespace(p)}/pod/{name(p)}",
                      f"Pod {namespace(p)}/{name(p)} asks for more {_CAPACITY_WORDS.get(res, res)} than any node has",
                      "It requests more than the largest node can ever offer, so it will never fit on the current "
                      "nodes (unless an autoscaled pool has bigger machines).",
                      "Lower the pod's request, or add a node group with machines large enough for it.",
                      f"kubectl describe pod {name(p)} -n {namespace(p)}",
                      [f"requests {res}: {_fmt(res, want)}", f"the largest node ({where or 'none'}) has "
                       f"{_fmt(res, best)} allocatable"], since=snap.now - (_age(snap, p) or 0),
                      namespaces=[namespace(p)], covers={_key(p)})


# ── blocked creation: quota and LimitRange ───────────────────────────────────

_CONTROLLERS = {"ReplicaSet": "replicasets", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets", "Job": "jobs",
                "ReplicationController": ""}


def _still_short(index: dict, kind: str, ns: str, who: str) -> bool | None:
    """Whether the controller still has fewer pods than it wants; None if it is not in the snapshot."""
    obj = index.get((kind, ns, who))
    if obj is None:
        return None
    s, st = spec(obj), status(obj)
    if kind in ("ReplicaSet", "StatefulSet"):
        return (s.get("replicas", 1) or 0) > (st.get("replicas") or 0)
    if kind == "DaemonSet":
        return (st.get("desiredNumberScheduled") or 0) > (st.get("currentNumberScheduled") or 0)
    done = any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
               for c in st.get("conditions") or [])
    return not done and not st.get("active")


_QUOTA = re.compile(r"(?:exceeded|failed) quota: ([\w.-]+)")
_LIMIT_RANGE = re.compile(r"(maximum|minimum) (cpu|memory|storage|ephemeral-storage) usage per \w+ is [^,\]]+, but "
                          r"(?:limit|request) is [^,\]]+|max limit to request ratio per \w+ is [^,\]]+, but provided "
                          r"ratio is [^,\]]+|(?:maximum|minimum) [\w-]+ usage per \w+ is [^,\]]+, but [^,\]]+")


def _owners_of_sets(snap: Snapshot) -> dict[tuple[str, str], str]:
    """(namespace, ReplicaSet) -> the Deployment that owns it."""
    out = {}
    for r in snap.get("replicasets"):
        ref = next((o for o in meta(r).get("ownerReferences") or [] if o.get("kind") == "Deployment"), None)
        if ref:
            out[(namespace(r), name(r))] = ref.get("name") or ""
    return out


@check("scheduling", needs=("events",), rank=20)
def sched_quota_blocks_creation(snap: Snapshot):
    """A ResourceQuota or LimitRange makes the API server refuse the pods a ReplicaSet, StatefulSet or Job creates."""
    index = {(kind, namespace(o), name(o)): o for kind, key in _CONTROLLERS.items() if key for o in snap.get(key)}
    deployments = _owners_of_sets(snap)
    groups: dict[tuple[str, str, str], dict] = defaultdict(lambda: {"who": [], "msgs": [], "since": None, "count": 0,
                                                                     "covers": set()})
    for e in events_about(snap, reasons=["FailedCreate"], within=1800):
        about = e.get("involvedObject") or e.get("regarding") or {}
        kind, who, ns = about.get("kind") or "", about.get("name") or "", about.get("namespace") or ""
        msg = e.get("message") or ""
        if kind not in _CONTROLLERS or "forbidden" not in msg:
            continue
        short = _still_short(index, kind, ns, who)
        if short is False or (short is None and snap.now - event_time(e) > 10 * 60):
            continue
        q = _QUOTA.search(msg)
        lr = _LIMIT_RANGE.search(msg)
        if q:
            key = (ns, "quota", q.group(1))
        elif lr:
            key = (ns, "limitrange", "")
        else:
            continue
        g = groups[key]
        if who not in g["who"]:
            g["who"].append(who)
        owner = deployments.get((ns, who)) if kind == "ReplicaSet" else None
        g["covers"].add(f"{ns}/deployment/{owner}" if owner else f"{ns}/{kind.lower()}/{who}")
        g["msgs"].append(msg)
        g["count"] += int(e.get("count") or 1)
        g["since"] = min(g["since"] or event_time(e), event_time(e))
    quotas = {(namespace(o), name(o)): o for o in snap.get("resourcequotas")}
    for (ns, kind, qname), g in sorted(groups.items()):
        n, first = len(g["who"]), g["who"][0]
        names = f"{_plural(n, 'workload')}" if n > 1 else first
        msg = g["msgs"][0]
        if kind == "quota":
            limited = re.search(r"limited: (.*)$", msg)
            res = ", ".join(re.findall(r"([\w.\-/]+)=", limited.group(1))) if limited else ""
            needs_limits = "must specify" in msg
            quota = quotas.get((ns, qname), {})
            used = [f"{k}: {(status(quota).get('used') or {}).get(k)} of {v} used"
                    for k, v in (status(quota).get("hard") or {}).items() if (status(quota).get("used") or {}).get(k)]
            yield Finding(
                "sched_quota_blocks_creation", "scheduling", "broken", f"{ns}/resourcequota/{qname}",
                f"ResourceQuota {qname} in {ns} is blocking new pods ({res or 'limits missing'}): {names} can't create "
                "pods",
                ("The quota requires every container to set limits, and these pods do not." if needs_limits else
                 "The namespace has used up the quota, so the API server refuses each new pod; the controllers retry "
                 "and the workloads stay short of replicas."),
                "Raise the quota, free what the namespace holds, or lower the pods' requests"
                + (" (and set limits on every container)." if needs_limits else "."),
                f"kubectl -n {ns} describe quota {qname}",
                (used[:2] + [_cut(msg)])[:5], since=g["since"], affects=n, namespaces=[ns], covers=g["covers"])
        else:
            rules = sorted({m.group(0) for m in _LIMIT_RANGE.finditer(msg)})
            yield Finding(
                "sched_quota_blocks_creation", "scheduling", "broken", f"{ns}/limitrange",
                f"A LimitRange in {ns} is rejecting the pods {names} tries to create",
                f"The pod spec breaks a LimitRange rule: {'; '.join(rules)}. The API server refuses every pod, so the "
                "workload stays short of replicas.",
                "Change the container's requests or limits to fit the LimitRange, or change the LimitRange.",
                f"kubectl -n {ns} describe limitrange", [_cut(msg)], since=g["since"], affects=n, namespaces=[ns],
                covers=g["covers"])


# ── priority and preemption ──────────────────────────────────────────────────

def _default_class(snap: Snapshot) -> dict | None:
    return next((c for c in snap.get("priorityclasses") if c.get("globalDefault") and (c.get("value") or 0) > 0), None)


def _unranked(snap: Snapshot) -> list[dict]:
    """Live pods that explicitly have priority 0 and no class: they were created before a default existed."""
    return [p for p in snap.get("pods") if spec(p).get("priority") == 0 and not spec(p).get("priorityClassName")
            and status(p).get("phase") in ("Running", "Pending") and not meta(p).get("deletionTimestamp")]


def _workload_prefix(pod_name: str) -> str:
    return pod_name.rsplit("-", 1)[0] if "-" in pod_name else pod_name


def _default_sentence(default: dict, low: list[dict]) -> str:
    return (f"The global-default PriorityClass {name(default)} (value {default.get('value')}) gives every new pod "
            f"without its own priority that rank, while {_plural(len(low), 'running pod')} have priority 0, so any "
            "new pod can evict them.")


@check("scheduling", needs=("events",), rank=40)
def sched_preempted(snap: Snapshot):
    """Pods evicted to make room for higher-priority ones, in the last hour."""
    victims: dict[tuple[str, str], dict] = {}
    for e in events_about(snap, kind="Pod", reasons=["Preempted"]):
        about = e.get("involvedObject") or e.get("regarding") or {}
        m = re.search(r"Preempted by (?:pod )?(\S+)", e.get("message") or "")
        victims.setdefault((about.get("namespace") or "", about.get("name") or ""),
                           {"by": m.group(1) if m else "", "msg": e.get("message") or "", "at": event_time(e)})
    holders = {(namespace(p), _workload_prefix(name(p))) for p in snap.get("pods") if _placeholder(p)}
    victims = {k: w for k, w in victims.items() if (k[0], _workload_prefix(k[1])) not in holders}  # evicted by design
    if not victims:
        return
    pods = {(namespace(p), name(p)): p for p in snap.get("pods")}
    by_uid = {meta(p).get("uid"): p for p in snap.get("pods") if meta(p).get("uid")}
    prefixes = {(ns, _workload_prefix(n)) for ns, n in victims}
    prod = sorted({ns for ns, _ in victims if _PROD.search(ns)})
    waiting = [p for p, _ in _stuck(snap) if (namespace(p), _workload_prefix(name(p))) in prefixes]
    cascade, first_by = False, None
    for who in sorted(victims.values(), key=lambda w: w["at"]):
        by = pods.get(tuple(who["by"].split("/", 1))) if "/" in who["by"] else by_uid.get(who["by"])
        first_by = first_by or by
        if "/" in who["by"]:
            ns, n = who["by"].split("/", 1)
            cascade |= (ns, _workload_prefix(n)) in prefixes
    default, low = _default_class(snap), _unranked(snap)
    bits = []
    if first_by is not None:
        rank = spec(first_by).get("priority")
        bits.append(f"The first eviction was by {namespace(first_by)}/{name(first_by)}"
                    + (f" (priority {rank})" if rank is not None else "") + ".")
    if default and low:
        bits.append(_default_sentence(default, low))
    if cascade:
        bits.append("The evicted workload's replacement pods are evicting each other in turn.")
    if waiting:
        bits.append(f"{_plural(len(waiting), 'replacement pod')} {'is' if len(waiting) == 1 else 'are'} still Pending.")
    shown = sorted(victims)
    n = len(victims)
    broken = bool(waiting)  # production victims are named in the title; broken needs replacements that cannot run
    yield Finding(
        "sched_preempted", "scheduling", "broken" if broken else "at_risk", f"{shown[0][0]}/pod/{shown[0][1]}",
        f"{_plural(n, 'pod')} {'was' if n == 1 else 'were'} preempted by higher-priority pods in the last hour"
        + (f", including production workloads ({', '.join(prod)})" if prod else ""),
        " ".join(bits) or "Higher-priority pods were scheduled by evicting these pods because nothing else had room.",
        "Give the evicted workload a PriorityClass at least as high as what evicted it, or add capacity so nothing "
        "needs to be evicted; see which classes exist and who uses them.",
        "kubectl get priorityclasses",
        [_cut(f"{ns}/{n}: {w['msg']}") for (ns, n), w in sorted(victims.items(), key=lambda kv: -kv[1]['at'])[:5]],
        since=min(w["at"] for w in victims.values()), affects=n,
        namespaces=sorted({ns for ns, _ in victims}),
        covers={_key(p) for p in waiting} | {f"{ns}/pod/{pod}" for ns, pod in victims})


@check("scheduling", needs=("pods", "priorityclasses"), rank=40)
def sched_default_priority(snap: Snapshot):
    """A global-default PriorityClass above pods that already run: the first new pod can evict them."""
    default, low = _default_class(snap), _unranked(snap)
    if not default or not low or events_about(snap, kind="Pod", reasons=["Preempted"]):
        return  # with Preempted events the preemption finding already tells this
    spaces = Counter(namespace(p) for p in low)
    yield Finding(
        "sched_default_priority", "scheduling", "at_risk", f"priorityclass/{name(default)}",
        f"A global-default PriorityClass ({name(default)}, {default.get('value')}) outranks "
        f"{_plural(len(low), 'pod')} that already run with priority 0",
        _default_sentence(default, low) + " It only bites once the cluster is full.",
        "Give the long-running workloads a PriorityClass at least that high before the cluster fills, or drop "
        "globalDefault from the class.",
        "kubectl get pods -A -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,PRIORITY:.spec.priority",
        [f"{ns}: {c} pods with priority 0" for ns, c in spaces.most_common(4)], affects=len(low),
        namespaces=sorted(spaces))


# ── all replicas on one node ─────────────────────────────────────────────────

def _tolerates(p: dict, taint: dict) -> bool:
    for t in spec(p).get("tolerations") or []:
        if t.get("effect") and t.get("effect") != taint.get("effect"):
            continue
        if t.get("operator") == "Exists" and not t.get("key"):
            return True
        if t.get("key") == taint.get("key") and (t.get("operator") == "Exists" or t.get("value") == taint.get("value")):
            return True
    return False


def _could_run_on(p: dict, n: dict) -> bool:
    if meta(n).get("deletionTimestamp") or spec(n).get("unschedulable"):
        return False
    if condition(n, "Ready").get("status") != "True":
        return False
    labels = meta(n).get("labels") or {}
    if any(labels.get(k) != v for k, v in (spec(p).get("nodeSelector") or {}).items()):
        return False
    return all(_tolerates(p, t) for t in spec(n).get("taints") or [] if t.get("effect") in ("NoSchedule", "NoExecute"))


@check("scheduling", needs=("pods", "nodes"), rank=40)
def sched_replicas_on_one_node(snap: Snapshot):
    """Every replica of a workload on one node while others could take them: that node is a single point of failure."""
    owners = _owners_of_sets(snap)
    wanted = {(namespace(d), name(d)): spec(d).get("replicas", 1) for d in snap.get("deployments")}
    wanted.update({(namespace(s), name(s)): spec(s).get("replicas", 1) for s in snap.get("statefulsets")})
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        kind, owner = _owner(p)
        if kind == "ReplicaSet":
            who = owners.get((namespace(p), owner)) or re.sub(r"-[a-z0-9]{5,10}$", "", owner)
        elif kind == "StatefulSet":
            who = owner
        else:
            continue
        if not meta(p).get("deletionTimestamp") and status(p).get("phase") != "Succeeded":
            groups[(namespace(p), who)].append(p)
    found = []
    for (ns, who), ps in sorted(groups.items()):
        placed = {spec(p).get("nodeName") for p in ps}
        if (len(ps) < 2 or len(placed) != 1 or None in placed or (wanted.get((ns, who), len(ps)) or 0) < 2
                or not all(ready(p) for p in ps) or any((_age(snap, p) or 0) < _NEW for p in ps)):
            continue
        sample = ps[0]
        s = spec(sample)
        if (s.get("topologySpreadConstraints") or (s.get("affinity") or {}).get("podAffinity")
                or (s.get("affinity") or {}).get("nodeAffinity")):
            continue  # it says where it wants to be, or it wants to be together: cannot judge
        host = next(iter(placed))
        if any(_could_run_on(sample, n) for n in snap.get("nodes") if name(n) != host):
            found.append((ns, who, len(ps), host))
    if not found:
        return
    first = found[0]
    yield Finding(
        "sched_replicas_on_one_node", "scheduling", "notice",
        f"{first[0]}/workload/{first[1]}" if len(found) == 1 else "cluster/workloads",
        (f"All {first[2]} replicas of {first[0]}/{first[1]} run on node {first[3]}" if len(found) == 1
         else f"{len(found)} workloads have every replica on a single node ({first[0]}/{first[1]} on {first[3]}, ...)"),
        "If that node fails, drains or is rebooted, the whole workload goes down at once; other nodes could have taken "
        "some of the replicas.",
        "Add pod anti-affinity or topologySpreadConstraints (spread over kubernetes.io/hostname and the zone) so "
        "replicas land on different nodes.",
        f"kubectl get pods -n {first[0]} -o wide",
        [f"{ns}/{who}: {c} replicas, all on {host}" for ns, who, c, host in found[:5]],
        affects=sum(c for _, _, c, _ in found), namespaces=sorted({ns for ns, _, _, _ in found}))


# ── nothing is scheduling at all ─────────────────────────────────────────────

@check("scheduling", needs=("pods",), rank=40)
def sched_scheduler_silent(snap: Snapshot):
    """Pods no scheduler has judged for minutes (no PodScheduled condition): their scheduler is down or absent."""
    by_scheduler: dict[str, list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        age = _age(snap, p)
        if (_unscheduled(p) and not condition(p, "PodScheduled") and age is not None and age >= _NEW
                and not (status(p).get("conditions") or [])):
            by_scheduler[spec(p).get("schedulerName") or "default-scheduler"].append(p)
    for who, ps in sorted(by_scheduler.items()):
        n = len(ps)
        default = who == "default-scheduler"
        yield Finding(
            "sched_scheduler_silent", "scheduling", "broken", f"scheduler/{who}",
            f"{_plural(n, 'pod')} {'has' if n == 1 else 'have'} not been looked at by "
            f"{'the scheduler' if default else 'scheduler ' + who} for over 5 minutes",
            ("The default kube-scheduler is likely not running, has lost its leader lease, or cannot reach the API "
             "server; a working scheduler marks every pod it cannot place with a reason." if default else
             f"The pods ask for scheduler {who}, which has not touched them: it is likely not installed, crashed, or "
             "the name is misspelled in the pod spec."),
            ("Check that kube-scheduler is running (on a managed cluster, the provider's control plane status)."
             if default else f"Check that the {who} scheduler is running, or remove schedulerName from the pods."),
            ("kubectl get pods -n kube-system -l component=kube-scheduler" if default else
             f"kubectl get pods -A | grep -i {who}"),
            [f"{namespace(p)}/{name(p)}: Pending for {dur(_age(snap, p) or 0)}, no PodScheduled condition"
             for p in ps[:5]],
            affects=n, namespaces=sorted({namespace(p) for p in ps}), covers={_key(p) for p in ps})
