"""Nodes: machines that are down, starved of memory or disk, rebooting, skewed or left cordoned.

Everything here reads node conditions, node events (they live about an hour), pods and, when there is a Prometheus,
node metrics. A node that is already reported as not ready absorbs the other signals about it into its own finding:
a dead node with memory pressure is one story.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..casualties import ts
from .base import (Finding, Snapshot, check, condition, event_time, events_about, meta, name, namespace, samples,
                   spec, status)

_NEW = 5 * 60  # a node or pod younger than this may still be joining or starting
_FLAP = 120  # a node that went not ready less than this ago may be a blip
_PRESSURE = ("MemoryPressure", "DiskPressure", "PIDPressure")
_UNITS = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15,
          "E": 1e18, "Ki": 2.0**10, "Mi": 2.0**20, "Gi": 2.0**30, "Ti": 2.0**40, "Pi": 2.0**50, "Ei": 2.0**60}
_QUANTITY = re.compile(r"\s*([+-]?\d+(?:\.\d+)?|\.\d+)((?:[eE][+-]?\d+)?)\s*(Ki|Mi|Gi|Ti|Pi|Ei|[numkKMGTPE])?\s*")


# ── small helpers (scheduling.py reuses quantity, pod_requests, dur, pods_by_node) ─────────────

def quantity(text) -> float | None:
    """A Kubernetes quantity as a number: cores for "500m", bytes for "1Gi"; None if it is not one."""
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    m = _QUANTITY.fullmatch(str(text))
    if not m:
        return None
    return float(m.group(1) + m.group(2)) * _UNITS[m.group(3) or ""]


def pod_requests(pod: dict, resource: str) -> float:
    """What the scheduler counts for a pod: its containers (and sidecars) added up, or the biggest init container."""
    def of(c):
        return quantity(((c.get("resources") or {}).get("requests") or {}).get(resource)) or 0.0

    s = spec(pod)
    running = sum(of(c) for c in s.get("containers") or [])
    inits = s.get("initContainers") or []
    running += sum(of(c) for c in inits if c.get("restartPolicy") == "Always")
    biggest_init = max([of(c) for c in inits if c.get("restartPolicy") != "Always"] or [0.0])
    return max(running, biggest_init) + (quantity((s.get("overhead") or {}).get(resource)) or 0.0)


def dur(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return "a minute" if seconds >= 45 else f"{int(seconds)} seconds"
    if seconds < 2 * 3600:
        return f"{round(seconds / 60)} minutes"
    if seconds < 2 * 86400:
        return f"{round(seconds / 3600)} hours"
    return f"{int(seconds // 86400)} days"


def _bytes(n: float) -> str:
    return f"{n / 2**30:.1f}Gi" if n >= 2**30 else f"{n / 2**20:.0f}Mi"


def _cut(text, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _ref(names: list[str]) -> str:
    names = sorted(names)
    return f"node/{names[0]}" if len(names) == 1 else "nodes/" + ",".join(names[:3]) + (
        f"+{len(names) - 3}" if len(names) > 3 else "")


def _age(snap: Snapshot, o: dict) -> float | None:
    created = ts(meta(o).get("creationTimestamp"))
    return snap.now - created if created else None


def _is_new(snap: Snapshot, o: dict) -> bool:
    age = _age(snap, o)
    return age is not None and age < _NEW


def pods_by_node(snap: Snapshot) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        if spec(p).get("nodeName"):
            out[spec(p)["nodeName"]].append(p)
    return out


def _live(p: dict) -> bool:
    return status(p).get("phase") not in ("Succeeded", "Failed")


def _owner(p: dict) -> tuple[str, str]:
    refs = meta(p).get("ownerReferences") or []
    ref = next((r for r in refs if r.get("controller")), refs[0] if refs else {})
    return ref.get("kind") or "", ref.get("name") or ""


def _traits(n: dict) -> dict[str, str]:
    labels, info = meta(n).get("labels") or {}, status(n).get("nodeInfo") or {}
    pool = next((labels[k] for k in ("karpenter.sh/nodepool", "eks.amazonaws.com/nodegroup",
                                     "cloud.google.com/gke-nodepool", "kubernetes.azure.com/agentpool", "agentpool",
                                     "alpha.eksctl.io/nodegroup-name", "kops.k8s.io/instancegroup")
                if labels.get(k)), "")
    zone = labels.get("topology.kubernetes.io/zone") or labels.get("failure-domain.beta.kubernetes.io/zone") or ""
    kind = labels.get("node.kubernetes.io/instance-type") or labels.get("beta.kubernetes.io/instance-type") or ""
    t = {"zone": zone, "node pool": pool, "instance type": kind, "kubelet version": info.get("kubeletVersion"),
         "OS image": info.get("osImage"), "kernel": info.get("kernelVersion")}
    return {k: v for k, v in t.items() if v}


def _shared(failing: list[dict], everyone: list[dict]) -> list[str]:
    """What every failing node has in common and no healthy node has: "zone eu-west-1b"."""
    gone = {name(n) for n in failing}
    healthy = [n for n in everyone if name(n) not in gone]
    if len(failing) < 2 or not healthy:
        return []
    out = []
    for key in ("zone", "node pool", "instance type", "kubelet version", "OS image", "kernel"):
        values = {_traits(n).get(key) for n in failing}
        if len(values) == 1 and None not in values:
            value = next(iter(values))
            if all(_traits(h).get(key) != value for h in healthy):  # only what no healthy node has says anything
                out.append(f"{key} {value}")
    return out


def _node_events(snap: Snapshot, *reasons: str, within: float = 3600) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for e in events_about(snap, kind="Node", reasons=reasons, within=within):
        out[(e.get("involvedObject") or e.get("regarding") or {}).get("name") or ""].append(e)
    return out


def _count(events: list[dict]) -> int:
    return sum(int(e.get("count") or 1) for e in events)


def _ready_state(n: dict) -> str:
    return condition(n, "Ready").get("status") or ""


def _unready(snap: Snapshot) -> list[dict]:
    """Nodes that have not been ready for a minute or more (and are not brand new or being deleted)."""
    out = []
    for n in snap.get("nodes"):
        c = condition(n, "Ready")
        if c.get("status") not in ("False", "Unknown") or meta(n).get("deletionTimestamp") or _is_new(snap, n):
            continue
        since = ts(c.get("lastTransitionTime"))
        if since and snap.now - since < _FLAP:
            continue
        out.append(n)
    return out


def _metric_by_node(snap: Snapshot, metric: str) -> dict[str, float]:
    """Lowest value of a per-node metric by node name; series are matched by their node label, or by instance IP."""
    names = {name(n) for n in snap.get("nodes")}
    ips = {a.get("address"): name(n) for n in snap.get("nodes") for a in status(n).get("addresses") or []}
    out: dict[str, float] = {}
    for labels, value in samples(snap, metric):
        labels = labels or {}
        host = (labels.get("instance") or "").rsplit(":", 1)[0]
        who = (labels["node"] if labels.get("node") in names else ips.get(host) or (host if host in names else "")
               or labels.get("node") or labels.get("instance") or "")
        if who:
            out[who] = min(value, out.get(who, value))
    return out


_EVICTION = re.compile(r"low on resource: ([\w-]+).*?Container (\S+) was using (\S+), request is (\S+)")


def _evicted(by_node: dict[str, list[dict]], node_name: str, resource: str) -> list[str]:
    """What the kubelet itself said when it evicted pods for a resource: it names the container using too much."""
    out = []
    for p in by_node.get(node_name, []):
        st = status(p)
        m = _EVICTION.search(st.get("message") or "")
        if st.get("reason") == "Evicted" and m and m.group(1) == resource:
            out.append(f"{namespace(p)}/{name(p)}: evicted, container {m.group(2)} was using {m.group(3)}, "
                       f"request {m.group(4)}")
    return out


# ── memory ───────────────────────────────────────────────────────────────────

def _no_memory_limit(p: dict) -> bool:
    cs = spec(p).get("containers") or []
    return bool(cs) and any(not quantity(((c.get("resources") or {}).get("limits") or {}).get("memory")) for c in cs)


def _kills(p: dict) -> int:
    """How many times the kernel killed a container of this pod (OOMKilled, or exit 137 with a restart)."""
    n = 0
    for cs in status(p).get("containerStatuses") or []:
        last = (cs.get("lastState") or {}).get("terminated") or {}
        if last.get("reason") == "OOMKilled" or (last.get("exitCode") == 137 and cs.get("restartCount")):
            n += max(1, int(cs.get("restartCount") or 0))
    return n


def _memory_story(snap: Snapshot, node_name: str, by_node: dict[str, list[dict]]) -> tuple[str, list[str], str]:
    """(a sentence about who is likely using the memory, evidence lines about them, what to do about it)."""
    pods = [p for p in by_node.get(node_name, []) if _live(p)]
    usage = {(lab.get("namespace"), lab.get("pod")): v for lab, v in samples(snap, "pod_memory_working_set")}
    rows = []
    for p in pods:
        used = usage.get((namespace(p), name(p)))
        if used is not None:
            rows.append((used, p))
    lines: list[str] = []
    if rows:
        rows.sort(key=lambda r: -r[0])
        for used, p in rows[:3]:
            req = pod_requests(p, "memory")
            kind, owner = _owner(p)
            lines.append(f"{namespace(p)}/{name(p)}: {_bytes(used)} in use, {_bytes(req) if req else 'no memory'} "
                         f"requested" + (f" ({kind} {owner})" if kind == "DaemonSet" else ""))
        used, top = rows[0]
        kind, owner = _owner(top)
        req = pod_requests(top, "memory")
        who = f"{namespace(top)}/{name(top)}" + (f", a DaemonSet pod ({owner})" if kind == "DaemonSet" else "")
        sentence = (f"The biggest consumer is {who}, using {_bytes(used)} against "
                    f"{_bytes(req) if req else 'no memory request'}"
                    + (", far more than it asked for" if not req or used > 2 * req else "") + ".")
        return sentence, lines, f"Set a memory limit and a realistic request on {namespace(top)}/{name(top)}."
    lines = _evicted(by_node, node_name, "memory")
    killed = sorted((p for p in pods if _kills(p)), key=lambda p: -_kills(p))
    for p in killed[:3]:
        kind, owner = _owner(p)
        lines.append(f"{namespace(p)}/{name(p)}: killed {_plural(_kills(p), 'time')} by the kernel"
                     + (f", {kind} {owner}" if kind == "DaemonSet" else "")
                     + (", no memory limit" if _no_memory_limit(p) else ""))
    if killed:
        top = killed[0]
        kind, owner = _owner(top)
        sentence = (f"Likely culprit: {namespace(top)}/{name(top)}"
                    + (f", a DaemonSet pod, so every node runs one ({owner})" if kind == "DaemonSet" else "")
                    + f", which was killed by the kernel {_plural(_kills(top), 'time')}"
                    + (" and has no memory limit, so nothing stops it growing until the node runs dry"
                       if _no_memory_limit(top) else "") + ".")
        return sentence, lines, (f"Set a memory limit and request on {namespace(top)}/{name(top)}, and look for "
                                 "restarts in every namespace, not just the application's.")
    if lines:
        return "The kubelet's own eviction message names the container using the most.", lines, \
            "Set a memory limit and a realistic request on that container."
    return "", lines, ""


@check("nodes", needs=("nodes",))
def node_out_of_memory(snap: Snapshot):
    """The node itself ran out of memory: pods are killed by the kernel instead of by their own limits."""
    skip = {name(n) for n in _unready(snap)} | _explained_by_jobs(snap)
    by_node = pods_by_node(snap)
    ooms = _node_events(snap, "SystemOOM", "OOMKilling")
    low = _metric_by_node(snap, "node_memory_available")
    hits: dict[str, dict] = {}
    for n in snap.get("nodes"):
        who = name(n)
        if who in skip:
            continue
        pressure = condition(n, "MemoryPressure").get("status") == "True"
        events = [e for e in ooms.get(who, []) if "Memory cgroup out of memory" not in (e.get("message") or "")]
        free = low.get(who)
        if pressure or events or (free is not None and free < 0.05):
            hits[who] = {"pressure": pressure, "events": events,
                         "free": free if free is not None and free < 0.05 else None}
    if not hits:
        return
    stories = {who: _memory_story(snap, who, by_node) for who in hits}
    worst = "broken" if any(h["pressure"] for h in hits.values()) else "at_risk"
    names = sorted(hits)
    first = hits[names[0]]
    seen = [("the kubelet reports memory pressure" if first["pressure"] else ""),
            (f"the kernel killed processes {_count(first['events'])} time(s) in the last hour"
             if first["events"] else ""),
            (f"only {first['free']:.0%} of memory is available" if first["free"] is not None else "")]
    what = "; ".join(s for s in seen if s)
    evidence: list[str] = []
    for who in names:
        evidence += stories[who][1][:3]
    for who in names[:2]:
        for e in hits[who]["events"][:1]:
            evidence.append(_cut(f"{who}: {e.get('reason')} x{int(e.get('count') or 1)}: {e.get('message')}"))
    sentence = next((stories[w][0] for w in names if stories[w][0]), "")
    step = next((stories[w][2] for w in names if stories[w][2]), "Find which pod uses the node's memory and give "
                "every container a memory limit; look at restarts in all namespaces, DaemonSets included.")
    cause = (f"The node itself ran out of memory ({what}), so the kernel killed processes outside any container limit. "
             + (sentence + " " if sentence else "")
             + ("This is likely an overcommitted node: pods using far more than they requested." if sentence else
                "Nothing the API keeps says which pod it was."))
    title = (f"Node {names[0]} ran out of memory" if len(names) == 1
             else f"{len(names)} nodes ran out of memory")
    yield Finding("node_out_of_memory", "nodes", worst, _ref(names), title, cause.strip(), step,
                  f"kubectl describe node {names[0]}", evidence[:5],
                  since=min((event_time(e) for h in hits.values() for e in h["events"]), default=None),
                  affects=sum(len([p for p in by_node.get(w, []) if _live(p)]) for w in names))


# ── not ready ────────────────────────────────────────────────────────────────

_HINTS = (
    (r"cni|network ?plugin|NetworkReady=false", "the node's network plugin (CNI) isn't ready"),
    (r"runtime (is )?(down|not ready)|runtime status check|docker daemon|containerd",
     "the container runtime on the node is down or not responding"),
    (r"PLEG", "the kubelet's pod lifecycle watcher is stuck: the runtime is too slow or the node is overloaded"),
    (r"stopped posting node status|NodeStatusUnknown",
     "the kubelet stopped reporting: the machine is down or hung, or it can't reach the API server"),
    (r"disk|no space|ephemeral", "the node is out of disk"),
)


def _hint(n: dict) -> str:
    c = condition(n, "Ready")
    text = f"{c.get('reason') or ''} {c.get('message') or ''}"
    return next((h for rx, h in _HINTS if re.search(rx, text, re.I)),
                "the kubelet reports it is not ready")


def _problems(n: dict) -> list[str]:
    """Other conditions that explain a node: pressure and node-problem-detector reports that are True."""
    out = [t for t in _PRESSURE if condition(n, t).get("status") == "True"]
    out += [c["type"] for c in status(n).get("conditions") or []
            if c.get("type") in _NPD_TRUE and c.get("status") == "True"]
    return out


@check("nodes", needs=("nodes",))
def node_not_ready(snap: Snapshot):
    """Nodes whose kubelet says not ready, or has stopped saying anything: pods on them are not running."""
    skip = _explained_by_jobs(snap)
    down = [n for n in _unready(snap) if name(n) not in skip]
    if not down:
        return
    everyone = snap.get("nodes")
    by_node = pods_by_node(snap)
    names = [name(n) for n in down]
    unknown = sum(_ready_state(n) == "Unknown" for n in down)
    since = min((ts(condition(n, "Ready").get("lastTransitionTime")) or snap.now for n in down), default=None)
    hints = Counter(_hint(n) for n in down)
    hint = hints.most_common(1)[0][0]
    shared = _shared(down, everyone)
    ooms = _node_events(snap, "SystemOOM")
    if len(down) == 1:
        c = condition(down[0], "Ready")
        title = f"Node {names[0]} is not ready" + (": its kubelet has stopped reporting" if unknown
                                                    else f" ({c.get('reason') or 'KubeletNotReady'})")
    elif len(down) == len(everyone):
        title = f"Every node is not ready: all {len(down)} of {len(everyone)} nodes are down"
    else:
        title = f"{len(down)} of {len(everyone)} nodes are not ready"
    bits = [f"For {dur(snap.now - since)}: {hint}." if since else f"{hint[0].upper()}{hint[1:]}."]
    if len(down) > 1:
        bits.append("They failed together" + (f" and have in common: {', '.join(shared)}. A change that reached them "
                    "at the same time (an update, a config push) is likely." if shared else
                    (": the cause is probably the cluster, not one machine." if len(down) == len(everyone) else ".")))
    extra = {t for n in down for t in _problems(n)}
    if extra:
        bits.append(f"Conditions also set on them: {', '.join(sorted(extra))}.")
    full = {w: v for w, v in _metric_by_node(snap, "node_disk_available").items() if w in names and v < 0.10}
    if full:
        bits.append(f"Disk is nearly full on {', '.join(sorted(full)[:3])} ({min(full.values()):.0%} free at the "
                    "lowest), which can stall the runtime and the kubelet.")
    evidence = []
    for n in down[:3]:
        c = condition(n, "Ready")
        evidence.append(_cut(f"{name(n)}: Ready={c.get('status')} ({c.get('reason')}): {c.get('message')}"))
    if len(down) > 3:
        evidence.append(f"and {len(down) - 3} more nodes in the same state")
    evidence += [f"{w}: {v:.0%} of disk space free" for w, v in sorted(full.items())[:1]]
    for n in down:
        if len(evidence) >= 5:
            break
        for line in _evicted(by_node, name(n), "memory")[:1]:
            evidence.append(line)
        if ooms.get(name(n)):
            story = _memory_story(snap, name(n), by_node)
            evidence += story[1][:1]
            evidence.append(_cut(f"{name(n)}: SystemOOM x{_count(ooms[name(n)])}: {ooms[name(n)][0].get('message')}"))
            bits.append(story[0])
    affects = sum(len([p for p in by_node.get(w, []) if _live(p)]) for w in names)
    step = ("Check whether the machines are up in the cloud console; if they are, read the kubelet and runtime logs on "
            "one (journalctl -u kubelet, journalctl -u containerd)." if unknown else
            "Read the kubelet and container runtime logs on the node (journalctl -u kubelet) and fix what the "
            "kubelet names; replace the node if it cannot be repaired.")
    yield Finding("node_not_ready", "nodes", "broken", _ref(names), title, " ".join(b for b in bits if b), step,
                  f"kubectl describe node {sorted(names)[0]}", evidence[:5], since=since, affects=affects)


# ── pressure and disk ────────────────────────────────────────────────────────

@check("nodes", needs=("nodes",))
def node_disk_full(snap: Snapshot):
    """Disk or inodes nearly gone: the kubelet evicts pods at 10% free and image cleanup cannot keep up."""
    skip = {name(n) for n in _unready(snap)} | _explained_by_jobs(snap)
    by_node = pods_by_node(snap)
    gc = _node_events(snap, "ImageGCFailed", "FreeDiskSpaceFailed")
    disk, inodes = _metric_by_node(snap, "node_disk_available"), _metric_by_node(snap, "node_inodes_free")
    known = {name(n) for n in snap.get("nodes")}
    hits: dict[str, dict] = {}
    for who in sorted(known | set(disk) | set(inodes)):
        if who in skip:
            continue
        n = next((x for x in snap.get("nodes") if name(x) == who), {})
        pressure = bool(n) and condition(n, "DiskPressure").get("status") == "True"
        bytes_free = disk.get(who) if disk.get(who, 1) < 0.10 else None
        inodes_free = inodes.get(who) if inodes.get(who, 1) < 0.10 else None
        failed = gc.get(who, [])
        if pressure or bytes_free is not None or inodes_free is not None or failed:
            hits[who] = {"pressure": pressure, "bytes": bytes_free, "inodes": inodes_free, "gc": failed}
    if not hits:
        return
    names = sorted(hits)
    broken = any(h["pressure"] or (h["bytes"] is not None and h["bytes"] < 0.05)
                 or (h["inodes"] is not None and h["inodes"] < 0.05) for h in hits.values())
    h = hits[names[0]]
    parts = [p for p in (("the kubelet reports DiskPressure" if h["pressure"] else ""),
                         (f"image garbage collection failed {_count(h['gc'])} time(s)" if h["gc"] else ""),
                         (f"{h['bytes']:.0%} of disk space is free" if h["bytes"] is not None else ""),
                         (f"{h['inodes']:.0%} of inodes are free" if h["inodes"] is not None else "")) if p]
    evidence = []
    for who in names:
        evidence += _evicted(by_node, who, "ephemeral-storage")[:2]
        for e in hits[who]["gc"][:1]:
            evidence.append(_cut(f"{who}: {e.get('reason')}: {e.get('message')}"))
        if hits[who]["bytes"] is not None:
            evidence.append(f"{who}: {hits[who]['bytes']:.0%} of disk space free")
        if hits[who]["inodes"] is not None:
            evidence.append(f"{who}: {hits[who]['inodes']:.0%} of inodes free")
    cause = f"On {names[0]}: {'; '.join(parts)}."
    if h["gc"]:
        cause += (" Image cleanup freed nothing, so the disk is likely full of something else: logs, emptyDir or "
                  "writable layers.")
    if h["inodes"] is not None:
        cause += " Running out of inodes means very many small files (logs, caches), even with bytes to spare."
    if any(_evicted(by_node, w, "ephemeral-storage") for w in names):
        cause += " The kubelet already evicted a pod for ephemeral storage and named the container."
    title = (f"Node {names[0]} is almost out of disk" if len(names) == 1
             else f"{len(names)} nodes are almost out of disk")
    yield Finding("node_disk_full", "nodes", "broken" if broken else "at_risk", _ref(names), title, cause,
                  "Find what fills the disk (kubectl debug node/%s -it --image=busybox, then du under /host) and clear "
                  "or grow the volume; the kubelet evicts pods once less than 10%% is free." % names[0],
                  f"kubectl describe node {names[0]}", evidence[:5],
                  affects=sum(len([p for p in by_node.get(w, []) if _live(p)]) for w in names))


@check("nodes", needs=("nodes",))
def node_pid_pressure(snap: Snapshot):
    """No process IDs left: containers cannot fork, so something on the node is leaking processes or threads."""
    skip = {name(n) for n in _unready(snap)} | _explained_by_jobs(snap)
    hit = [n for n in snap.get("nodes") if name(n) not in skip and condition(n, "PIDPressure").get("status") == "True"]
    if not hit:
        return
    names = [name(n) for n in hit]
    by_node = pods_by_node(snap)
    msg = condition(hit[0], "PIDPressure").get("message")
    yield Finding(
        "node_pid_pressure", "nodes", "broken", _ref(names),
        f"Node {names[0]} has run out of process IDs" if len(names) == 1
        else f"{len(names)} nodes have run out of process IDs",
        "The kubelet reports PIDPressure: a pod is likely forking processes or threads without end, and the kubelet is "
        "evicting pods while new ones cannot start.",
        "Find the pod with the most processes on the node and fix or limit it (the kubelet's podPidsLimit caps it).",
        f"kubectl describe node {names[0]}", [_cut(f"{names[0]}: PIDPressure: {msg}")],
        affects=sum(len([p for p in by_node.get(w, []) if _live(p)]) for w in names))


# ── conditions from node-problem-detector and cloud agents ───────────────────

_NPD_TRUE = {  # condition type -> (severity, what it is)
    "KernelDeadlock": ("broken", "a kernel deadlock"), "ReadonlyFilesystem": ("broken", "a read-only filesystem"),
    "CorruptDockerOverlay2": ("broken", "a corrupt Docker overlay2 filesystem"),
    "ContainerRuntimeProblem": ("broken", "a failed container runtime"),
    "DockerProblem": ("broken", "a failed Docker daemon"),
    "KubeletProblem": ("broken", "a failed kubelet"),
    "FrequentKubeletRestart": ("at_risk", "a kubelet that keeps restarting"),
    "FrequentDockerRestart": ("at_risk", "a Docker daemon that keeps restarting"),
    "FrequentContainerdRestart": ("at_risk", "a containerd that keeps restarting"),
    "NetworkUnavailable": ("broken", "no pod network (the CNI or cloud routes are not set up)"),
}
_NPD_FALSE = {  # node-monitoring agents that write True = healthy
    "ContainerRuntimeReady": ("broken", "a container runtime that is not running"),
    "KubeletReady": ("broken", "a kubelet that is unhealthy"), "KernelReady": ("broken", "kernel problems"),
    "StorageReady": ("broken", "storage problems"), "NetworkingReady": ("broken", "networking problems"),
}
_NPD_ADVICE = {
    "KernelDeadlock": "Reboot or replace the node; read the kernel log (dmesg) first if you need the cause.",
    "ReadonlyFilesystem": "Cordon and drain the node and replace it: the disk was remounted read-only after errors.",
    "CorruptDockerOverlay2": "Replace the node, or stop the runtime, clear its image storage and restart.",
}


@check("nodes", needs=("nodes",))
def node_host_problem(snap: Snapshot):
    """Problems that node-problem-detector (or a cloud node agent) writes onto the node as conditions."""
    skip = {name(n) for n in _unready(snap)} | _explained_by_jobs(snap)
    found: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for n in snap.get("nodes"):
        if name(n) in skip or meta(n).get("deletionTimestamp"):
            continue
        for c in status(n).get("conditions") or []:
            kind, state = c.get("type"), c.get("status")
            if (kind in _NPD_TRUE and state == "True") or (kind in _NPD_FALSE and state == "False"):
                since = ts(c.get("lastTransitionTime"))
                if kind == "NetworkUnavailable" and (_is_new(snap, n) or (since and snap.now - since < _NEW)):
                    continue  # a new node has no routes for its first minutes
                found[kind].append((n, c))
    by_node = pods_by_node(snap)
    for kind, rows in sorted(found.items()):
        sev, what = (_NPD_TRUE.get(kind) or _NPD_FALSE[kind])
        names = [name(n) for n, _ in rows]
        title = (f"Node {names[0]} has {what}" if len(names) == 1
                 else f"{len(names)} nodes have {what}")
        evidence = [_cut(f"{name(n)}: {c.get('reason')}: {c.get('message')}") for n, c in rows[:4]]
        since = min((ts(c.get("lastTransitionTime")) or snap.now for _, c in rows), default=None)
        yield Finding("node_host_problem", "nodes", sev, _ref(names), title,
                      f"The condition {kind} is set on the node, as reported by node-problem-detector or a node agent: "
                      f"{what}.",
                      _NPD_ADVICE.get(kind, "Read the node's logs for the condition's reason and replace the node if "
                                      "it cannot be repaired."),
                      f"kubectl describe node {sorted(names)[0]}", evidence, since=since,
                      affects=sum(len([p for p in by_node.get(w, []) if _live(p)]) for w in names))


# ── reboots ──────────────────────────────────────────────────────────────────

@check("nodes", needs=("nodes",))
def node_reboots(snap: Snapshot):
    """A node that rebooted more than once in the last hour is crashing or being rebooted over and over."""
    boots = {n: es for n, es in _node_events(snap, "Rebooted").items() if _count(es) >= 2}
    boots = {n: es for n, es in boots.items() if n in {name(x) for x in snap.get("nodes")}}
    if not boots:
        return
    names = sorted(boots)
    lost = _node_events(snap, "NodeNotReady")
    evidence = [_cut(f"{n}: {_count(boots[n])} reboots, last: {boots[n][0].get('message')}") for n in names[:3]]
    evidence += [_cut(f"{n}: NodeNotReady x{_count(lost[n])}") for n in names if lost.get(n)][:2]
    first = names[0]
    yield Finding(
        "node_reboots", "nodes", "at_risk", _ref(names),
        f"Node {first} rebooted {_count(boots[first])} times in the last hour" if len(names) == 1
        else f"{len(names)} nodes rebooted more than once in the last hour",
        "Likely a kernel panic or a hardware or hypervisor fault, or an automatic reboot (unattended upgrades) that "
        "keeps firing; pods on the node restart every time.",
        "Read the node's previous boot log (journalctl -b -1, or the cloud's serial console) for a panic or "
        "out-of-memory kill; if nothing explains it, replace the node.",
        f"kubectl describe node {first}", evidence[:5],
        since=min(event_time(e) for es in boots.values() for e in es))


# ── cordoned, skew, leases ───────────────────────────────────────────────────

_REPLACING = ("ToBeDeletedByClusterAutoscaler", "DeletionCandidateOfClusterAutoscaler", "karpenter.sh/disrupted")


def _cordoned_at(n: dict) -> float | None:
    times = [ts(f.get("time")) for f in meta(n).get("managedFields") or []
             if "f:unschedulable" in ((f.get("fieldsV1") or {}).get("f:spec") or {})]
    return max((t for t in times if t), default=None)


@check("nodes", needs=("nodes",))
def node_cordoned_long(snap: Snapshot):
    """A node nobody uncordoned: capacity that is paid for and unused, and the next drain has less room."""
    everyone = snap.get("nodes")
    rows = []
    for n in everyone:
        taints = {t.get("key") for t in spec(n).get("taints") or []}
        if not spec(n).get("unschedulable") or meta(n).get("deletionTimestamp") or taints & set(_REPLACING):
            continue
        when = _cordoned_at(n)
        if when and snap.now - when >= 86400:
            rows.append((n, snap.now - when))
    if not rows:
        return
    names = [name(n) for n, _ in rows]
    longest = max(age for _, age in rows)
    everything = len(rows) == len(everyone)
    yield Finding(
        "node_cordoned_long", "nodes", "at_risk" if everything else "notice", _ref(names),
        f"Node {names[0]} has been cordoned for {dur(rows[0][1])}" if len(rows) == 1
        else f"{len(rows)} nodes have been cordoned for up to {dur(longest)}",
        "Nothing new is scheduled on it, and it looks forgotten rather than being drained for work."
        + (" Every node is cordoned: nothing new can start anywhere." if everything else ""),
        "Uncordon it if the maintenance is over (kubectl uncordon), or finish draining and remove it.",
        f"kubectl describe node {names[0]}", [f"{name(n)}: cordoned for {dur(age)}" for n, age in rows[:5]],
        since=snap.now - longest)


_VERSION = re.compile(r"v?(\d+)\.(\d+)")


def _minor(text: str) -> tuple[int, int] | None:
    m = _VERSION.match(text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


@check("nodes", needs=("nodes",))
def node_version_skew(snap: Snapshot):
    """Kubelets outside the supported distance from the API server: unsupported, and fails in odd ways on upgrades."""
    api = _minor(snap.version)
    if not api or api[0] != 1:
        return
    bad = []
    for n in snap.get("nodes"):
        v = (status(n).get("nodeInfo") or {}).get("kubeletVersion")
        kube = _minor(v or "")
        if not kube or kube[0] != 1:
            continue
        behind = api[1] - kube[1]
        if behind < 0 or behind > (3 if kube[1] >= 25 else 2):
            bad.append((n, v, behind))
    if not bad:
        return
    names = [name(n) for n, _, _ in bad]
    versions = sorted({v for _, v, _ in bad})
    newer = any(b < 0 for _, _, b in bad)
    yield Finding(
        "node_version_skew", "nodes", "at_risk", _ref(names),
        (f"Node {names[0]} runs kubelet {bad[0][1]}, which is not supported with API server {snap.version}"
         if len(bad) == 1 else
         f"{len(bad)} nodes run kubelet versions not supported with API server {snap.version}: {', '.join(versions)}"),
        ("A kubelet must not be newer than the API server. " if newer else
         "A kubelet may be at most three minor versions behind the API server (two before 1.25). ")
        + "Outside that, API changes can break the node without warning.",
        "Upgrade the nodes to a supported kubelet version (or roll back the control plane change), oldest first.",
        "kubectl get nodes -o wide", [f"{name(n)}: kubelet {v}" for n, v, _ in bad[:5]])


@check("nodes", needs=("nodes", "leases"))
def node_stale_lease(snap: Snapshot):
    """A kubelet that stopped renewing its lease but whose node still says Ready: the control plane has not noticed."""
    renewed = {}
    for lease in snap.get("leases"):
        t = ts(spec(lease).get("renewTime"))
        if t:
            renewed[name(lease)] = t
    stale, seen = [], 0
    for n in snap.get("nodes"):
        if _ready_state(n) != "True" or _is_new(snap, n) or name(n) not in renewed:
            continue
        seen += 1
        if snap.now - renewed[name(n)] >= 5 * 60:
            stale.append((n, snap.now - renewed[name(n)]))
    if not stale:
        return
    names = [name(n) for n, _ in stale]
    everywhere = len(stale) == seen and seen >= 2
    yield Finding(
        "node_stale_lease", "nodes", "at_risk", _ref(names),
        f"Node {names[0]}'s kubelet stopped renewing its lease {dur(stale[0][1])} ago but the node still says Ready"
        if len(stale) == 1 else f"{len(stale)} nodes stopped renewing their leases but still say Ready",
        ("Every node's lease is stale while all report Ready: the node lifecycle controller in kube-controller-manager "
         "is likely not running, so dead nodes are not being marked down (or the clock where this ran is off by "
         "minutes)." if everywhere else
         "Likely the kubelet is hung or cut off from the API server and the control plane has not yet marked the node "
         "down, so its pods are still counted as running."),
        "Check the control plane's controller manager first if several nodes look like this; otherwise read the "
        "kubelet log on the node.",
        f"kubectl get lease -n kube-node-lease {names[0]}",
        [f"{name(n)}: lease last renewed {dur(age)} ago" for n, age in stale[:5]], affects=len(stale))


# ── pods the kubelet never took up ───────────────────────────────────────────

@check("nodes", needs=("nodes", "pods"))
def node_kubelet_not_acting(snap: Snapshot):
    """Pods bound to a node for minutes that its kubelet never acknowledged, on a node that still says Ready."""
    ready = {name(n) for n in snap.get("nodes") if _ready_state(n) == "True" and not _is_new(snap, n)}
    stuck: dict[str, list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        who = spec(p).get("nodeName")
        age = _age(snap, p)
        if (who in ready and status(p).get("phase") == "Pending" and not status(p).get("startTime")
                and not meta(p).get("deletionTimestamp") and age is not None and age >= _NEW):
            stuck[who].append(p)
    for who, ps in sorted(stuck.items()):
        if len(ps) < 2:
            continue
        yield Finding(
            "node_kubelet_not_acting", "nodes", "broken", f"node/{who}",
            f"The kubelet on node {who} has not picked up {len(ps)} pods assigned to it for over 5 minutes",
            "Likely the kubelet is behind or stuck (overloaded node, slow API server calls, a hung runtime) while "
            "the node still reports Ready, so pods are bound there but nothing starts them.",
            "Read the kubelet log on the node for throttling or errors, and move the pods by cordoning the node and "
            "deleting them if it does not recover.",
            f"kubectl describe node {who}",
            [f"{namespace(p)}/{name(p)}: Pending for {dur(_age(snap, p) or 0)}, no startTime" for p in ps[:5]],
            affects=len(ps))


# ── a Job that takes nodes down ──────────────────────────────────────────────

def _job_done(job: dict) -> bool:
    return any(c.get("type") in ("Complete", "Failed", "SuccessCriteriaMet") and c.get("status") == "True"
               for c in status(job).get("conditions") or [])


def _job_killers(snap: Snapshot) -> dict[tuple[str, str], dict]:
    """Jobs whose pods sat on two or more nodes that are down or starved of memory: the Job moves from node to node."""
    bad = {name(n) for n in _unready(snap)}
    bad |= {name(n) for n in snap.get("nodes") if any(condition(n, t).get("status") == "True" for t in _PRESSURE)}
    bad |= set(_node_events(snap, "SystemOOM"))
    if not bad:
        return {}
    done = {(namespace(j), name(j)) for j in snap.get("jobs") if _job_done(j)}
    pods: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        kind, owner = _owner(p)
        if kind == "Job" and status(p).get("phase") != "Succeeded" and spec(p).get("nodeName") in bad:
            pods[(namespace(p), owner)].append(p)
    out = {}
    for key, ps in pods.items():
        nodes_ = sorted({spec(p)["nodeName"] for p in ps})
        if len(nodes_) >= 2 and key not in done:
            out[key] = {"nodes": nodes_, "pods": ps}
    return out


def _explained_by_jobs(snap: Snapshot) -> set[str]:
    return {n for j in _job_killers(snap).values() for n in j["nodes"]}


@check("nodes", needs=("nodes", "pods"))
def node_job_killing_nodes(snap: Snapshot):
    """One Job whose pods keep landing on nodes that then fail: the Job controller feeds it the next node."""
    for (ns, job), j in sorted(_job_killers(snap).items()):
        ps, names = j["pods"], j["nodes"]
        unlimited = all(_no_memory_limit(p) for p in ps)
        yield Finding(
            "node_job_killing_nodes", "nodes", "broken", f"{ns}/job/{job}",
            f"Job {ns}/{job} is taking nodes down: its pods have been on {len(names)} nodes that are failing",
            "Each time a node fails the Job controller creates a replacement pod, which lands on the next node. "
            "Likely the Job exhausts memory or CPU on whatever node it runs on"
            + (" and its pods have no memory limit, so nothing contains it." if unlimited else "."),
            f"Suspend or delete the Job now ({ns}/{job}) so the remaining nodes can recover, then give its containers "
            "memory limits and fix what makes it so hungry.",
            f"kubectl -n {ns} describe job {job}",
            [f"{name(p)} on {spec(p)['nodeName']} ({status(p).get('phase')})" for p in ps[:4]]
            + [f"nodes failing: {', '.join(names[:5])}"], affects=len(ps))
