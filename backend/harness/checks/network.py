"""Cluster networking: Services and what backs them, Ingress and Gateway API, the pod network (CNI, kube-proxy), pod
sandboxes, conntrack, NetworkPolicy and LoadBalancers.

Most of these leave a plain mark in the API (a selector that matches nothing, a backend that does not exist). Where the
API cannot prove a fault (a numeric targetPort, a NetworkPolicy the CNI may not enforce) the check says "likely" and
stays silent unless several facts agree.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..casualties import ts
from .base import (
    Finding,
    NotChecked,
    Snapshot,
    check,
    condition,
    events_about,
    meta,
    name,
    namespace,
    ready,
    samples,
    selects,
    spec,
    status,
)

SETTLE = 300  # seconds a new object gets before it is called stuck
LB_WAIT = 600  # a cloud load balancer takes a few minutes; past this, an error event means it failed
LB_SILENT = 1800  # a pending LoadBalancer without any event this long likely has nothing provisioning it
CONNTRACK_WARN, CONNTRACK_FULL = 0.8, 0.95
SANDBOX_REASONS = ("FailedCreatePodSandBox", "FailedCreatePodSandbox")
LB_FAIL_REASONS = ("SyncLoadBalancerFailed", "FailedBuildModel", "FailedDeployModel", "AllocationFailed")
# The pod network, Service proxy and policy DaemonSets, by name: a pod of one that is not ready breaks pods on its node
NETWORK_DS = re.compile(
    r"(rke2-)?(kube-proxy|aws-node|calico-node|cilium|kube-flannel(-ds.*)?|weave-net|antrea-agent|canal"
    r"|kube-router|kindnet|azure-cns|azure-npm|ovnkube-node|anetd)"
)
NETWORK_NS = {
    "kube-system",
    "kube-flannel",
    "calico-system",
    "flannel",
    "cilium",
    "weave",
    "antrea",
    "kube-router",
    "openshift-ovn-kubernetes",
    "openshift-sdn",
}
# CNIs that read NetworkPolicy objects: kindnet's manifest lists networkpolicies (kind's const_cni.go), GKE Dataplane V2
# is anetd, aws-node only with --enable-network-policy=true (see _enforcers). flannel and kube-proxy enforce none.
ENFORCES = re.compile(
    r"(rke2-)?(calico-node|cilium|canal|weave-net|antrea-agent|kube-router|ovnkube-node|azure-npm|kindnet|anetd)"
)
SIDECARS = {"istio-proxy", "istio-init", "linkerd-proxy", "linkerd-init", "queue-proxy"}
EXPORTER = re.compile(r"exporter|metrics|prometheus", re.I)  # a container that only exports metrics
SIDE_PORT = re.compile(r"metric|prom|stat|health|debug|admin|pprof|jmx|probe|exporter", re.I)  # extra ports are normal
ROLE_KEY = re.compile(r"role|primary|master|replica|leader|follower|writer|reader", re.I)  # labels set at run time
GROUP_AT = 3  # more distinct findings than this of one kind become one finding that says how many there are


# ── reading objects ──────────────────────────────────────────────────────────


def _short(text, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _age(o: dict, now: float) -> float:
    """Seconds since creation; 0 when unknown, so an object without a date is never called stuck."""
    return max(0.0, now - (ts(meta(o).get("creationTimestamp")) or now))


def _labels(o: dict) -> dict:
    return meta(o).get("labels") or {}


def _key(o: dict) -> tuple[str, str]:
    return namespace(o), name(o)


def _ref(o: dict, kind: str) -> str:
    return f"{namespace(o)}/{kind}/{name(o)}"


def _terminal(pod: dict) -> bool:
    return status(pod).get("phase") in ("Succeeded", "Failed")


def _leaving(pod: dict) -> bool:
    return bool(meta(pod).get("deletionTimestamp"))


def _ready_at(pod: dict, now: float) -> float:
    """When the pod last changed readiness, else when it was created, else now (unknown means young)."""
    return ts(condition(pod, "Ready").get("lastTransitionTime")) or ts(meta(pod).get("creationTimestamp")) or now


def _settled(pod: dict, now: float) -> bool:
    return _age(pod, now) >= SETTLE and now - _ready_at(pod, now) >= SETTLE


def _pods_by_ns(snap: Snapshot) -> dict[str, list[dict]]:
    out = defaultdict(list)
    for p in snap.get("pods"):
        if not _terminal(p):
            out[namespace(p)].append(p)
    return out


class _Index:
    """Items by namespace and label pair: a Service's selector then reaches its candidates without scanning every pod
    (10,000 pods and 5,000 Services would otherwise be 50 million comparisons)."""

    def __init__(self, items, ns_of, labels_of):
        self.labels_of = labels_of
        self.by_ns: dict[str, list] = defaultdict(list)
        self.by_pair: dict[tuple, list] = defaultdict(list)
        for it in items:
            ns, labels = ns_of(it), labels_of(it)
            self.by_ns[ns].append(it)
            for k, v in labels.items():
                self.by_pair[(ns, k, v)].append(it)

    def match(self, ns: str, selector: dict | None) -> list:
        if not selector:
            return []
        if "matchLabels" in selector or "matchExpressions" in selector:
            return [i for i in self.by_ns.get(ns, []) if selects(selector, self.labels_of(i))]
        lists = [self.by_pair.get((ns, k, v)) for k, v in selector.items()]
        if any(not rows for rows in lists):
            return []
        return [i for i in min(lists, key=len) if selects(selector, self.labels_of(i))]


def _pod_index(snap: Snapshot) -> _Index:
    return _Index([p for p in snap.get("pods") if not _terminal(p)], namespace, _labels)


def _pod_ref(pod: dict) -> str:
    return f"{namespace(pod)}/pod/{name(pod)}"


def _dur(seconds: float) -> str:
    if seconds >= 2 * 86400:
        return f"{round(seconds / 86400)} days"
    if seconds >= 2 * 3600:
        return f"{round(seconds / 3600)} hours"
    return f"{round(seconds / 60)} min"


def _more(lines: list[str], limit: int) -> list[str]:
    """The first ``limit`` lines, and how many more there are when some are cut."""
    return lines[:limit] + ([f"and {len(lines) - limit} more"] if len(lines) > limit else [])


def _is_dns_service(svc: dict) -> bool:
    return (
        namespace(svc) == "kube-system" and (name(svc) == "kube-dns" or _labels(svc).get("k8s-app") == "kube-dns")
    ) or (namespace(svc) == "openshift-dns" and name(svc) == "dns-default")


def _plain(svc: dict, now: float) -> bool:
    """A Service that is meant to have pods behind it: a selector, not headless, not ExternalName, not brand new, and
    not the DNS Service (the dns checks own that)."""
    sp = spec(svc)
    return (
        bool(sp.get("selector"))
        and sp.get("type") != "ExternalName"
        and sp.get("clusterIP") != "None"
        and not _is_dns_service(svc)
        and _age(svc, now) >= SETTLE
    )


def _templates(snap: Snapshot) -> list[tuple[str, str, str, dict, int | None]]:
    """(namespace, kind, name, pod-template labels, replicas) of every workload that makes pods."""
    out = []
    for key, kind in (
        ("deployments", "Deployment"),
        ("statefulsets", "StatefulSet"),
        ("daemonsets", "DaemonSet"),
        ("replicasets", "ReplicaSet"),
        ("jobs", "Job"),
        ("cronjobs", "CronJob"),
    ):
        for w in snap.get(key):
            tpl = (
                spec(w).get("template") or ((spec(w).get("jobTemplate") or {}).get("spec") or {}).get("template") or {}
            )
            out.append(
                (namespace(w), kind, name(w), (tpl.get("metadata") or {}).get("labels") or {}, spec(w).get("replicas"))
            )
    return out


def _ingress_backends(ing: dict):
    """(service, port number, port name, host, path) of every Service backend of an Ingress. Resource backends and
    ALB's `use-annotation` actions are not Service backends and are left out."""
    sp = spec(ing)
    found = []
    for b, host, path in [((sp.get("defaultBackend") or {}), "", "(default)")] + [
        ((p.get("backend") or {}), r.get("host") or "", p.get("path") or "/")
        for r in sp.get("rules") or []
        for p in (r.get("http") or {}).get("paths") or []
    ]:
        s = b.get("service") or {}
        port = s.get("port") or {}
        if s.get("name") and port.get("name") != "use-annotation":
            found.append((s["name"], port.get("number"), port.get("name"), host, path))
    return found


def _route_backends(route: dict):
    ns = namespace(route)
    for r in spec(route).get("rules") or []:
        for b in r.get("backendRefs") or []:
            if b.get("name") and b.get("kind", "Service") == "Service":
                yield b.get("namespace") or ns, b["name"]


def _exposed(snap: Snapshot) -> set[tuple[str, str]]:
    """Services that something outside them relies on: an Ingress or route backend, a LoadBalancer or NodePort."""
    out = {(namespace(i), b[0]) for i in snap.get("ingresses") for b in _ingress_backends(i)}
    out |= set(b for r in snap.get("httproutes") for b in _route_backends(r))
    out |= {_key(s) for s in snap.get("services") if spec(s).get("type") in ("LoadBalancer", "NodePort")}
    return out


def _node_state(snap: Snapshot) -> dict[str, str]:
    return {name(n): condition(n, "Ready").get("status") or "" for n in snap.get("nodes")}


def _why(snap: Snapshot, pod: dict, nodes: dict[str, str]) -> tuple[str, str]:
    """(short label, one-line detail) for a pod that is not ready."""
    st = status(pod)
    css = st.get("containerStatuses") or []
    restarts = sum(int(cs.get("restartCount") or 0) for cs in css)
    waiting = next((w for cs in css if (w := (cs.get("state") or {}).get("waiting")) and w.get("reason")), {})
    last = next(
        ((cs.get("lastState") or {}).get("terminated") for cs in css if (cs.get("lastState") or {}).get("terminated")),
        {},
    )
    tail = (f", {restarts} restarts" if restarts else "") + (
        f", last {last.get('reason') or 'exit'}"
        + (f" (exit code {last['exitCode']})" if last.get("exitCode") is not None else "")
        if last
        else ""
    )
    node = spec(pod).get("nodeName") or ""
    if st.get("phase") == "Pending" and condition(pod, "PodScheduled").get("reason") == "Unschedulable":
        msg = condition(pod, "PodScheduled").get("message")
        return "unschedulable", f"{name(pod)}: unschedulable: {_short(msg, 140)}"
    if waiting:
        label = "stuck in ContainerCreating" if waiting["reason"] == "ContainerCreating" else waiting["reason"]
        return label, f"{name(pod)}: {waiting['reason']}{tail}" + (
            f": {_short(waiting.get('message'), 100)}" if waiting.get("message") else ""
        )
    if node and nodes.get(node, "True") != "True":
        return "on a node that is not Ready", f"{name(pod)}: its node {node} is not Ready"
    for e in events_about(snap, kind="Pod", name=name(pod), namespace=namespace(pod), reasons=["Unhealthy"]):
        if "probe failed" in str(e.get("message") or ""):
            return "failing its readiness probe", f"{name(pod)}: {_short(e.get('message'), 160)}"
    return "not ready", f"{name(pod)}: running but not ready{tail}"


def _sandbox_class(message: str) -> str:
    """What a FailedCreatePodSandBox message is about. A bare `failed (add)` is any plugin's refusal, so it is its own
    class and the plugin's words are quoted: it must not be read as "the CNI agent is down"."""
    m = message.lower()
    if re.search(r"failed to assign an? ip|no ip addresses available|failed to allocate for range|ipam", m):
        return "ip"
    if re.search(r"failed to get sandbox image|pause image|pause:\d", m):
        return "image"
    if "network-attachment-definition" in m:
        return "nad"
    if re.search(
        r"network plugin is not ready|cni plugin not initialized|cni config uninitialized|no networks found|"
        r"failed to find plugin|connection refused",
        m,
    ):
        return "cni"
    if "failed (add)" in m:
        return "plugin"
    return "other"


def _plugin_said(message: str) -> str:
    """The plugin's own words from a sandbox failure: `plugin type="calico" ... failed (add): <this>`."""
    kind = re.search(r'plugin type="([^"]+)"', message)
    said = message.split("failed (add): ", 1)[1] if "failed (add): " in message else message
    return (f"{kind.group(1)}: " if kind else "") + _short(said, 190)


def _sandbox_victims(snap: Snapshot) -> list[dict]:
    """Pods that have been Pending in ContainerCreating for a while with a recent FailedCreatePodSandBox event."""
    out = []
    for p in snap.get("pods"):
        st = status(p)
        if (
            st.get("phase") != "Pending"
            or _terminal(p)
            or _leaving(p)
            or not spec(p).get("nodeName")
            or _age(p, snap.now) < SETTLE
        ):
            continue
        if any(
            ((cs.get("state") or {}).get("waiting") or {}).get("reason")
            not in (None, "ContainerCreating", "PodInitializing")
            for cs in st.get("containerStatuses") or []
        ):
            continue
        evs = events_about(snap, kind="Pod", name=name(p), namespace=namespace(p), reasons=SANDBOX_REASONS, within=1800)
        if evs:
            msg = str(evs[0].get("message") or evs[0].get("note") or "")
            out.append({"pod": p, "cls": _sandbox_class(msg), "message": msg, "node": spec(p).get("nodeName")})
    return out


def _closest(selector: dict, candidates: list[tuple[str, dict]]) -> str:
    """The workload or pod whose labels are nearest to a selector that matches nothing, as one sentence, or ''."""
    best, score = None, 0
    for who, labels in candidates:
        s = sum(2 for k, v in selector.items() if labels.get(k) == v) + sum(
            1 for k in selector if k in labels and labels[k] != selector[k]
        )
        if s > score:
            best, score = (who, labels), s
    if not best:
        return ""
    who, labels = best
    diff = [
        f"{k}={labels[k]} (selector says {k}={v})" if k in labels else f"no {k} label (selector says {k}={v})"
        for k, v in selector.items()
        if labels.get(k) != v
    ]
    return f"closest: {who} has " + "; ".join(diff[:2]) if diff else ""


def _sel(selector: dict) -> str:
    return ",".join(f"{k}={v}" for k, v in selector.items())


# ── repairs a finding shows by itself ────────────────────────────────────────

# a selector on one of these usually chooses a release on purpose, so a mismatch is not a typo to correct
RELEASE_KEYS = frozenset({"version", "track", "stage", "color", "colour", "slot", "release", "env", "environment",
                          "tier", "revision", "variant", "deployment"})


def _distance(a: str, b: str) -> int:
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        nxt = [i]
        for j, y in enumerate(b, 1):
            nxt.append(min(row[j] + 1, nxt[j - 1] + 1, row[j - 1] + (x != y)))
        row = nxt
    return row[-1]


def _typo(a: str, b: str) -> bool:
    """One or two slips in a longish word; never two names that differ by a number (v1, v2)."""
    a, b = str(a), str(b)
    if re.sub(r"\d+", "", a) == re.sub(r"\d+", "", b):
        return False
    d = _distance(a, b)
    return d <= 2 and d * 4 <= max(len(a), len(b))


def _template_labels(workload: dict) -> dict:
    return (((spec(workload).get("template") or {}).get("metadata") or {}).get("labels")) or {}


def _only_owner(snap: Snapshot, ns: str, selector: dict) -> dict | None:
    """The one Deployment this selector reaches, when it reaches no other workload."""
    found = [(kind, w) for kind in ("deployments", "statefulsets", "daemonsets") for w in snap.get(kind)
             if namespace(w) == ns and selects(selector, _template_labels(w))]
    return found[0][1] if len(found) == 1 and found[0][0] == "deployments" else None


def _fix(dep: dict, service: dict) -> dict:
    return {"workload": {"namespace": namespace(dep), "deployment": name(dep)}, "service": service}


def _selector_fix(snap: Snapshot, svc: dict) -> dict | None:
    """The Deployment named like the Service differs from its selector by one mistyped value."""
    ns, selector = namespace(svc), spec(svc)["selector"]
    named = [d for d in snap.get("deployments") if namespace(d) == ns and name(d) == name(svc)]
    if len(named) != 1:
        return None
    labels = _template_labels(named[0])
    wrong = [k for k, v in selector.items() if labels.get(k) != v]
    if len(wrong) != 1 or wrong[0] not in labels or wrong[0].lower() in RELEASE_KEYS:
        return None
    if not _typo(selector[wrong[0]], labels[wrong[0]]):
        return None
    corrected = {**selector, wrong[0]: labels[wrong[0]]}
    if _only_owner(snap, ns, corrected) is not named[0]:
        return None
    return _fix(named[0], {"name": name(svc), "selector": corrected})


def _port_fix(snap: Snapshot, svc: dict, port: int, backing: list[dict]) -> dict | None:
    """A one-port Service names a port nobody declares, and every pod behind it declares exactly one."""
    declared = [_ports(p, app=True)[2] for p in backing]
    if len(spec(svc).get("ports") or []) != 1 or not declared or len(declared[0]) != 1 \
            or any(d != declared[0] for d in declared):
        return None
    dep = _only_owner(snap, namespace(svc), spec(svc)["selector"])
    if dep is None:
        return None
    return _fix(dep, {"name": name(svc), "ports": [{"port": port, "target_port": next(iter(declared[0]))}]})


# ── Services and their pods ──────────────────────────────────────────────────


@check(
    "network",
    needs=("services", "pods", "deployments", "statefulsets", "daemonsets", "replicasets", "jobs", "cronjobs"),
    rank=80,
)
def service_selects_no_pods(snap: Snapshot):
    """A Service whose selector matches no pod and no workload's pod template: nothing can ever back it. A workload
    scaled to zero, or one whose pods have not appeared yet, is normal and is not reported. A selector that fails only
    on a role label (a database's replica Service with one instance) is a notice."""
    pods = _pod_index(snap)
    temps = _Index(_templates(snap), lambda t: t[0], lambda t: t[3])
    exposed = _exposed(snap)
    typos, roles = [], []
    for svc in snap.get("services"):
        if not _plain(svc, snap.now) or meta(svc).get("ownerReferences"):
            continue  # an operator-owned Service (Argo Rollouts, KubeVirt) lives and dies with the pods it creates
        sel, ns = spec(svc).get("selector"), namespace(svc)
        if pods.match(ns, sel) or temps.match(ns, sel):
            continue
        rest = {k: v for k, v in sel.items() if not ROLE_KEY.search(k)}
        if rest and len(rest) < len(sel) and (pods.match(ns, rest) or temps.match(ns, rest)):
            roles.append((svc, sel))
        else:
            typos.append((svc, sel, _key(svc) in exposed))

    def near(ns: str, sel: dict) -> str:
        return _closest(
            sel,
            [(f"pod {name(p)}", _labels(p)) for p in pods.by_ns.get(ns, [])]
            + [(f"{t[1]} {t[2]}", t[3]) for t in temps.by_ns.get(ns, [])],
        )

    cause = (
        "No pod in the namespace carries these labels, and no workload's pod template does either, so the Service has "
        "no endpoints and callers are refused; likely a typo in the selector or in the workload's labels."
    )
    command = "kubectl -n {ns} get pods --show-labels"
    if len(typos) > GROUP_AT:
        used = sum(1 for b in typos if b[2])
        yield Finding(
            "service_selects_no_pods",
            "network",
            "broken" if used else "at_risk",
            "services/no-pods",
            f"{len(typos)} Services select no pods: "
            f"{', '.join(f'{namespace(b[0])}/{name(b[0])}' for b in typos[:3])} and {len(typos) - 3} more",
            cause,
            "Fix each selector (or the labels of its workload) so they agree; start with the exposed ones.",
            command.format(ns=namespace(typos[0][0])),
            _more([f"{namespace(b[0])}/{name(b[0])}: selector {_sel(b[1])}" for b in typos], 5),
            affects=len(typos),
            namespaces=sorted({namespace(b[0]) for b in typos}),
        )
    else:
        for svc, sel, used in typos:
            n = near(namespace(svc), sel)
            yield Finding(
                "service_selects_no_pods",
                "network",
                "broken" if used else "at_risk",
                _ref(svc, "service"),
                f"Service {namespace(svc)}/{name(svc)} selects no pods (selector {_sel(sel)})",
                cause,
                "Make the selector match the labels of the pods it should serve (or the workload's pod labels).",
                command.format(ns=namespace(svc)),
                [f"selector {_sel(sel)}: 0 pods and no workload template match"] + ([n] if n else []),
                namespaces=[namespace(svc)],
                fix=_selector_fix(snap, svc),
            )
    role_cause = (
        "No pod currently carries the role label this Service selects on (the rest of the selector matches); roles are "
        "set at run time, so this is normal when no instance has the role (a one-instance database's replica Service)."
    )
    if len(roles) > GROUP_AT:
        yield Finding(
            "service_selects_no_pods",
            "network",
            "notice",
            "services/no-role-pods",
            f"{len(roles)} Services select pods by a role that no pod has now",
            role_cause,
            "Nothing, if the role is meant to be empty; otherwise find why no pod took the role.",
            command.format(ns=namespace(roles[0][0])),
            _more([f"{namespace(r[0])}/{name(r[0])}: selector {_sel(r[1])}" for r in roles], 5),
            affects=len(roles),
            namespaces=sorted({namespace(r[0]) for r in roles}),
        )
    else:
        for svc, sel in roles:
            yield Finding(
                "service_selects_no_pods",
                "network",
                "notice",
                _ref(svc, "service"),
                f"Service {namespace(svc)}/{name(svc)} selects pods by a role that no pod has now ({_sel(sel)})",
                role_cause,
                "Nothing, if the role is meant to be empty; otherwise find why no pod took the role.",
                command.format(ns=namespace(svc)),
                [f"selector {_sel(sel)}: the pods match without the role label"],
                namespaces=[namespace(svc)],
            )


@check("network", needs=("services", "pods"), rank=80)
def service_pods_not_ready(snap: Snapshot):
    """A Service whose pods exist but none is Ready for several minutes. Pods leaving and young pods are not counted.
    One finding per set of pods, however many Services share them."""
    pods = _pod_index(snap)
    nodes = _node_state(snap)
    groups: dict[tuple, tuple[list[dict], list[dict]]] = {}
    for svc in snap.get("services"):
        if not _plain(svc, snap.now) or spec(svc).get("publishNotReadyAddresses"):
            continue
        backing = pods.match(namespace(svc), spec(svc)["selector"])
        live = [p for p in backing if not _leaving(p)]
        if not backing or not live or any(ready(p) for p in backing) or not all(_settled(p, snap.now) for p in live):
            continue
        key = (namespace(svc), tuple(sorted(name(p) for p in live)))
        groups.setdefault(key, (live, []))[1].append(svc)
    if len(groups) > GROUP_AT:
        # many sets of pods, one story each: group them by what is wrong with the pods
        by_cause: dict[str, list[tuple[str, list[dict], list[dict]]]] = defaultdict(list)
        for (ns, _), (live, svcs) in groups.items():
            by_cause[Counter(_why(snap, p, nodes)[0] for p in live).most_common(1)[0][0]].append((ns, live, svcs))
        for cause, rows in by_cause.items():
            all_svcs = [s for _, _, svcs in rows for s in svcs]
            all_pods = [p for _, live, _ in rows for p in live]
            ns0, live0, svcs0 = rows[0]
            yield Finding(
                "service_pods_not_ready",
                "network",
                "broken",
                "services/no-ready-pods",
                f"{len(all_svcs)} Services have no ready pods: their pods are {cause}",
                "The pods exist but none behind these Services is Ready, so they have no endpoints and callers fail.",
                "Read why one of the pods fails and fix that; the others likely share the cause.",
                f"kubectl -n {ns0} describe pod {name(live0[0])}",
                _more([f"{namespace(s)}/{name(s)}" for s in all_svcs], 5),
                since=min(_ready_at(p, snap.now) for p in all_pods),
                affects=len(all_svcs),
                namespaces=sorted({ns for ns, _, _ in rows}),
                covers={_pod_ref(p) for p in all_pods},
            )
        return
    for (ns, names), (live, svcs) in groups.items():
        why = [_why(snap, p, nodes) for p in live]
        kinds = Counter(w[0] for w in why)
        label = next(iter(kinds)) if len(kinds) == 1 else "not ready (" + ", ".join(kinds) + ")"
        top = kinds.most_common(1)[0][0]
        first = svcs[0]
        n = len(live)
        detail = {
            "CrashLoopBackOff": "the containers keep crashing, so the Service has no one to send to",
            "ImagePullBackOff": "the image cannot be pulled",
            "ErrImagePull": "the image cannot be pulled",
            "unschedulable": "the scheduler cannot place them",
            "stuck in ContainerCreating": "they cannot start",
            "failing its readiness probe": "they run but fail their readiness probe",
            "on a node that is not Ready": "their node is not Ready",
        }.get(top, "they are not passing readiness")
        shared = (
            [f"Services sharing these pods: {', '.join(f'{namespace(s)}/{name(s)}' for s in svcs[:4])}"]
            if len(svcs) > 1
            else []
        )
        step = (
            "Read why the pods fail and fix that: the Service has no endpoints until one is Ready."
            if top != "unschedulable"
            else "Free capacity or fix the scheduling constraint so a pod can start."
        )
        command = (
            f"kubectl -n {ns} logs {names[0]} --previous"
            if top == "CrashLoopBackOff"
            else f"kubectl -n {ns} describe pod {names[0]}"
        )
        yield Finding(
            "service_pods_not_ready",
            "network",
            "broken",
            _ref(first, "service"),
            f"Service {ns}/{name(first)} has no ready pods: "
            + (f"its only pod is {label}" if n == 1 else f"all {n} are {label}"),
            f"The pods exist but none is Ready, so the Service has no endpoints and callers get errors: {detail}.",
            step,
            command,
            (shared + _more([w[1] for w in why], 4))[:6],
            since=min(_ready_at(p, snap.now) for p in live),
            affects=len(svcs),
            namespaces=[ns],
            covers={_pod_ref(p) for p in live},
        )


def _ports(pod: dict, *, app: bool) -> tuple[set[int], set[str], set[int]]:
    """(port numbers, port names, port numbers that are not metrics-like) the pod's containers declare. ``app``: only
    the application's own containers, not a mesh sidecar or an exporter. Named ports are looked up across every
    container (Knative's private Service targets ports its queue-proxy sidecar declares by name), so only the numeric
    guess uses ``app``."""
    nums, names, serving = set(), set(), set()
    for c in (spec(pod).get("containers") or []) + (spec(pod).get("initContainers") or []):
        if app and (c.get("name") in SIDECARS or EXPORTER.search(c.get("name") or "")):
            continue
        for p in c.get("ports") or []:
            if p.get("containerPort") is not None:
                nums.add(int(p["containerPort"]))
                if not SIDE_PORT.search(p.get("name") or ""):
                    serving.add(int(p["containerPort"]))
            if p.get("name"):
                names.add(p["name"])
    return nums, names, serving


def _probe_ports(pod: dict) -> set[int]:
    out = set()
    for c in spec(pod).get("containers") or []:
        for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
            pr = c.get(probe) or {}
            for kind in ("httpGet", "tcpSocket", "grpc"):
                port = (pr.get(kind) or {}).get("port")
                if isinstance(port, int):
                    out.add(port)
    return out


@check("network", needs=("services", "pods"), rank=80)
def service_target_port_unmatched(snap: Snapshot):
    """A Service port whose targetPort no container of its pods declares. A named port that no pod declares can never
    get an endpoint. A numeric one is only reported when everything points one way (containerPort is optional)."""
    pods = _pod_index(snap)
    bad = []
    for svc in snap.get("services"):
        if not _plain(svc, snap.now):
            continue
        backing = [p for p in pods.match(namespace(svc), spec(svc)["selector"]) if not _leaving(p)]
        ports = spec(svc).get("ports") or []
        if not backing:
            continue
        every_decl = [_ports(p, app=False) for p in backing]
        app_ports = [_ports(p, app=True) for p in backing]
        app_nums = [a[0] for a in app_ports]
        named, numeric = [], []
        for sp in ports:
            target = sp.get("targetPort", sp.get("port"))
            if isinstance(target, str) and not target.isdigit():
                if all(target not in d[1] for d in every_decl):
                    named.append((sp.get("port"), target))
                continue
            if target is None or len(ports) != 1:
                continue
            target = int(target)
            every = set().union(*app_nums)
            if (
                all(a[2] for a in app_ports)  # a pod that declares only metrics-like ports proves nothing
                and len(every) == 1
                and all(target not in d[0] for d in every_decl)
                and all(target not in _probe_ports(p) for p in backing)
                and all(ready(p) for p in backing)
                and not SIDE_PORT.search(f"{name(svc)} {sp.get('name') or ''}")
            ):
                numeric.append((sp.get("port"), target, every))
        if named or numeric:
            bad.append((svc, named, numeric, every_decl, backing))
    if not bad:
        return
    covers = {_pod_ref(p) for b in bad for p in b[4]}
    if len(bad) > GROUP_AT:
        broke = any(b[1] for b in bad)
        yield Finding(
            "service_target_port_unmatched",
            "network",
            "broken" if broke else "at_risk",
            "services/target-port",
            f"{len(bad)} Services send a port to a container port that no pod declares: "
            f"{', '.join(f'{namespace(b[0])}/{name(b[0])}' for b in bad[:3])} and {len(bad) - 3} more",
            "A named targetPort is looked up in each pod's declared container ports, so a Service whose pods lack the "
            "name has no endpoints for that port; a numeric one is a likely wrong port.",
            "Fix each Service's targetPort (or name the container port in its workload).",
            f"kubectl -n {namespace(bad[0][0])} get svc {name(bad[0][0])} -o yaml",
            _more(
                [
                    f"{namespace(b[0])}/{name(b[0])}: "
                    + (f"targetPort '{b[1][0][1]}'" if b[1] else f"targetPort {b[2][0][1]}")
                    for b in bad
                ],
                5,
            ),
            affects=len(bad),
            namespaces=sorted({namespace(b[0]) for b in bad}),
            covers=covers,
        )
        return
    for svc, named, numeric, decl, backing in bad:
        names = sorted({n for d in decl for n in d[1]})
        cover = {_pod_ref(p) for p in backing}
        if named:
            port, target = named[0]
            yield Finding(
                "service_target_port_unmatched",
                "network",
                "broken",
                _ref(svc, "service"),
                f"Service {namespace(svc)}/{name(svc)} sends port {port} to container port '{target}', "
                "which no pod declares",
                "A named targetPort is looked up in each pod's declared container ports; none has it, so the "
                "Service has no endpoints for this port and every call fails.",
                f"Name the container port '{target}' in the workload, or point the Service at a port that exists.",
                f"kubectl -n {namespace(svc)} get pods -l {_sel(spec(svc)['selector'])} --show-labels",
                [
                    f"Service port {port} -> targetPort '{target}'",
                    f"pods declare named ports: {', '.join(names) or 'none'}",
                ],
                namespaces=[namespace(svc)],
                covers=cover,
                fix=_port_fix(snap, svc, port, backing) if len(named) == 1 else None,
            )
        else:
            port, target, every = numeric[0]
            yield Finding(
                "service_target_port_unmatched",
                "network",
                "at_risk",
                _ref(svc, "service"),
                f"Service {namespace(svc)}/{name(svc)} sends port {port} to {target}, "
                f"but its pods declare only {sorted(every)[0]}",
                f"The Service likely sends to the wrong port: the pods declare one port ({sorted(every)[0]}), "
                f"no probe uses {target}, and the Service sends to {target}. containerPort is optional, so this is "
                "inferred, not proven.",
                f"Check which port the app listens on, then set targetPort ({target} now) to it.",
                f"kubectl -n {namespace(svc)} get svc {name(svc)} -o yaml",
                [f"Service port {port} -> targetPort {target}", f"container ports declared: {sorted(every)[0]}"],
                namespaces=[namespace(svc)],
                covers=cover,
            )


# ── Ingress, IngressClass, Gateway API ───────────────────────────────────────


@check("network", needs=("ingresses", "services"))
def ingress_backend_missing(snap: Snapshot):
    """Ingress backends that name a Service that does not exist, or a port the Service does not have."""
    services = {_key(s): s for s in snap.get("services")}
    groups: dict[tuple, list[str]] = defaultdict(list)
    for ing in snap.get("ingresses"):
        if _age(ing, snap.now) < SETTLE:
            continue
        for svc_name, number, pname, host, path in _ingress_backends(ing):
            s = services.get((namespace(ing), svc_name))
            port = number if number is not None else pname
            where = f"{namespace(ing)}/{name(ing)}: {host or '*'}{path} -> {svc_name}:{port}"
            if s is None:
                groups[(namespace(ing), svc_name, None)].append(where)
            elif spec(s).get("type") != "ExternalName" and port is not None:
                have = spec(s).get("ports") or []
                if not any(sp.get("port") == number or (pname and sp.get("name") == pname) for sp in have):
                    groups[(namespace(ing), svc_name, port)].append(where)
    if len(groups) > GROUP_AT:
        wheres = [w for ws in groups.values() for w in ws]
        yield Finding(
            "ingress_backend_missing",
            "network",
            "broken",
            "ingresses/backends",
            f"{len(groups)} Ingress backends point at Services that do not exist or lack the port: "
            f"{', '.join(f'{ns}/{sv}' for ns, sv, _ in list(groups)[:3])} and {len(groups) - 3} more",
            "The Ingress controller has no backend for these routes, so requests get a 503 or 404.",
            "Create the missing Services or point each Ingress at a Service and port that exist.",
            f"kubectl -n {next(iter(groups))[0]} get ingress,svc",
            _more(wheres, 5),
            affects=len({w.split(":")[0] for w in wheres}),
            namespaces=sorted({ns for ns, _, _ in groups}),
        )
        return
    for (ns, svc_name, port), wheres in groups.items():
        n = len({w.split(":")[0] for w in wheres})
        who = f"{n} Ingresses" if n > 1 else f"Ingress {wheres[0].split(':')[0]}"
        if port is None:
            title = f"{who} {'point' if n > 1 else 'points'} at Service {ns}/{svc_name}, which does not exist"
            cause = "The Ingress controller has no backend for these routes, so requests get a 503 or 404."
            step = f"Create Service {svc_name} in {ns}, or change the Ingress backend to the Service that exists."
            evidence = _more(wheres, 4)
        else:
            have = (
                ", ".join(
                    str(sp.get("name") or sp.get("port")) for sp in spec(services[(ns, svc_name)]).get("ports") or []
                )
                or "none"
            )
            title = (
                f"{who} {'ask' if n > 1 else 'asks'} for port {port} of Service {ns}/{svc_name}, which has no such port"
            )
            cause = "The Ingress backend names a port the Service does not expose, so the controller has no target."
            step = f"Use one of the Service's ports ({have}) in the Ingress, or add the port to the Service."
            evidence = _more(wheres, 3) + [f"Service {svc_name} has ports: {have}"]
        yield Finding(
            "ingress_backend_missing",
            "network",
            "broken",
            f"{ns}/service/{svc_name}",
            title,
            cause,
            step,
            f"kubectl -n {ns} get ingress,svc",
            evidence,
            affects=n,
            namespaces=[ns],
        )


@check("network", needs=("ingresses", "ingressclasses"))
def ingress_class_missing(snap: Snapshot):
    """An Ingress whose ingressClassName names an IngressClass that does not exist: no controller serves it. An Ingress
    that already has a load balancer address is being served (some controllers, Contour among them, match the class by
    name and need no IngressClass object), so it is left alone."""
    have = {name(c) for c in snap.get("ingressclasses")}
    groups: dict[str, list[dict]] = defaultdict(list)
    for ing in snap.get("ingresses"):
        cls = spec(ing).get("ingressClassName")
        legacy = (meta(ing).get("annotations") or {}).get("kubernetes.io/ingress.class")
        served = (status(ing).get("loadBalancer") or {}).get("ingress")
        if not cls or cls in have or legacy or served or cls in ("gce", "gce-internal") or _age(ing, snap.now) < SETTLE:
            continue
        groups[cls].append(ing)
    for cls, ings in groups.items():
        n = len(ings)
        first = ings[0]
        yield Finding(
            "ingress_class_missing",
            "network",
            "broken",
            f"ingressclass/{cls}",
            (
                f"Ingress {namespace(first)}/{name(first)} asks for IngressClass '{cls}', which does not exist"
                if n == 1
                else f"{n} Ingresses ask for IngressClass '{cls}', which does not exist"
            ),
            "A controller only serves Ingresses of a class it owns, so no controller picks these up and they "
            "route nothing; likely the controller is not installed, or was installed under another class name.",
            f"Install the controller for '{cls}', or set ingressClassName to an existing class.",
            "kubectl get ingressclass",
            [f"existing IngressClasses: {', '.join(sorted(have)) or 'none'}"]
            + _more([f"{namespace(i)}/{name(i)}" for i in ings], 3),
            affects=n,
            namespaces=sorted({namespace(i) for i in ings}),
        )


def _conditions(o: dict, conds: list[dict], types: tuple[str, ...]) -> list[dict]:
    """Conditions of the given types that are False and not stale (the controller has seen the latest generation)."""
    gen = meta(o).get("generation")
    out = []
    for c in conds or []:
        seen = c.get("observedGeneration")
        if c.get("type") in types and c.get("status") == "False" and not (gen and seen and seen < gen):
            out.append(c)
    return out


def _bad_gateways(snap: Snapshot) -> dict[str, dict]:
    """ "namespace/name" -> what is wrong with a Gateway: {"gateway": lines, "address": lines, "listeners": {name:
    lines}}. "address" is Programmed=False for want of an address, which is a load balancer that does not exist yet."""
    out = {}
    for gw in snap.get("gateways"):
        if _age(gw, snap.now) < SETTLE:
            continue
        item = {"gateway": [], "address": [], "listeners": {}}
        for c in _conditions(gw, status(gw).get("conditions"), ("Accepted", "Programmed")):
            line = f"{c['type']}={c['status']} {c.get('reason') or ''}: {_short(c.get('message'), 120)}".replace(
                " :", ":"
            )
            item["address" if c.get("reason") == "AddressNotAssigned" else "gateway"].append(line)
        for ls in status(gw).get("listeners") or []:
            lines = [
                f"listener {ls.get('name')}: {c['type']}={c['status']} {c.get('reason') or ''}: "
                f"{_short(c.get('message'), 100)}"
                for c in _conditions(gw, ls.get("conditions"), ("Accepted", "Programmed", "ResolvedRefs"))
            ]
            if lines:
                item["listeners"][ls.get("name") or "?"] = lines
        if item["gateway"] or item["address"] or item["listeners"]:
            out["/".join(_key(gw))] = item
    return out


@check("network", needs=("gateways",))
def gateway_not_accepted(snap: Snapshot):
    """A Gateway its controller did not accept or could not program, or one of whose listeners is bad (then only that
    listener is affected). A Gateway still waiting for an address is a notice, as a pending LoadBalancer is."""
    broken, notices = [], []
    for key, item in _bad_gateways(snap).items():
        ns, gname = key.split("/", 1)
        if item["gateway"]:
            accepted = not any(line.startswith("Accepted=") for line in item["gateway"])
            broken.append(
                (
                    key,
                    f"Gateway {key} is not {'programmed' if accepted else 'accepted'}: no traffic reaches its routes",
                    "The Gateway controller reports the Gateway as failed, so the routes on it are not served.",
                    item["gateway"] + [line for ls in item["listeners"].values() for line in ls],
                )
            )
        elif item["listeners"]:
            listeners = sorted(item["listeners"])
            broken.append(
                (
                    key,
                    f"Gateway {key} has a bad listener ({', '.join(listeners)}): only that listener is affected",
                    "The controller reports the listener as failed, so routes attached to it are not served; the "
                    "Gateway's other listeners are fine.",
                    [line for ls in item["listeners"].values() for line in ls],
                )
            )
        if item["address"] and not item["gateway"]:
            age = _age(next(g for g in snap.get("gateways") if _key(g) == (ns, gname)), snap.now)
            if age >= LB_SILENT:
                notices.append((key, item["address"]))
    if len(broken) > GROUP_AT:
        yield Finding(
            "gateway_not_accepted",
            "network",
            "broken",
            "gateways/not-accepted",
            f"{len(broken)} Gateways are not accepted, not programmed or have a bad listener: "
            f"{', '.join(b[0] for b in broken[:3])} and {len(broken) - 3} more",
            "The Gateway controller reports these Gateways or their listeners as failed, so the routes attached to "
            "them are not served.",
            "Fix what each condition says (class, listener certificate, address) and let the controller reconcile.",
            f"kubectl -n {broken[0][0].split('/')[0]} describe gateway {broken[0][0].split('/')[1]}",
            _more([f"{b[0]}: {_short(b[3][0], 120)}" for b in broken], 5),
            affects=len(broken),
            namespaces=sorted({b[0].split("/")[0] for b in broken}),
        )
    else:
        for key, title, cause, lines in broken:
            ns, gname = key.split("/", 1)
            yield Finding(
                "gateway_not_accepted",
                "network",
                "broken",
                f"gateway/{key}",
                title,
                cause,
                "Fix what the condition says (class, address, listener certificate) and let the controller reconcile.",
                f"kubectl -n {ns} describe gateway {gname}",
                _more([_short(line) for line in lines], 5),
                namespaces=[ns],
            )
    for key, lines in notices[:GROUP_AT]:
        ns, gname = key.split("/", 1)
        yield Finding(
            "gateway_not_accepted",
            "network",
            "notice",
            f"gateway/{key}",
            f"Gateway {key} has no address yet",
            "Its controller has not been given a load balancer address; usually nothing in this cluster provisions "
            "load balancers (kind, bare metal) or the cloud refused, as the LoadBalancer Service of the Gateway says.",
            "Look at the Gateway's LoadBalancer Service; install a load balancer provider if the cluster has none.",
            f"kubectl -n {ns} describe gateway {gname}",
            [_short(line) for line in lines],
            namespaces=[ns],
        )


@check("network", needs=("httproutes",))
def httproute_not_accepted(snap: Snapshot):
    """HTTPRoutes their Gateway did not accept, or whose backends it cannot resolve (grouped by Gateway and reason)."""
    gone = {k for k, v in _bad_gateways(snap).items() if v["gateway"]}
    groups: dict[tuple, list[tuple[dict, str]]] = defaultdict(list)
    for r in snap.get("httproutes"):
        for parent in status(r).get("parents") or []:
            pref = parent.get("parentRef") or {}
            pkey = f"{pref.get('namespace') or namespace(r)}/{pref.get('name') or ''}"
            if pkey in gone:
                continue
            for c in _conditions(r, parent.get("conditions"), ("Accepted", "ResolvedRefs")):
                groups[(pkey, c["type"], c.get("reason") or "")].append((r, _short(c.get("message"), 120)))
    if len(groups) > GROUP_AT:
        items = [i for rows in groups.values() for i in rows]
        yield Finding(
            "httproute_not_accepted",
            "network",
            "broken",
            "httproutes/not-accepted",
            f"{len(items)} HTTPRoute problems across {len(groups)} Gateway and reason groups: "
            f"{', '.join(f'{k[0]} {k[2]}' for k in list(groups)[:3])} and {len(groups) - 3} more",
            "The Gateway refused these routes or cannot resolve their backends, so what they describe is not served.",
            "Fix what each condition's message says (parent, listener, allowed namespaces, or the backend Service).",
            f"kubectl -n {namespace(items[0][0])} describe httproute {name(items[0][0])}",
            _more([f"{namespace(r)}/{name(r)}: {msg}" for r, msg in items], 5),
            affects=len(items),
            namespaces=sorted({namespace(r) for r, _ in items}),
        )
        return
    for (pkey, kind, reason), items in groups.items():
        n = len(items)
        first = items[0][0]
        if kind == "Accepted":
            title = (
                f"{n} HTTPRoutes are not accepted by Gateway {pkey}: {reason}"
                if n > 1
                else f"HTTPRoute {namespace(first)}/{name(first)} is not accepted by Gateway {pkey}: {reason}"
            )
            cause = "The Gateway refused the route, so nothing it describes is served."
        else:
            title = (
                f"{n} HTTPRoutes have backends Gateway {pkey} cannot resolve: {reason}"
                if n > 1
                else f"HTTPRoute {namespace(first)}/{name(first)} has a backend Gateway {pkey} cannot resolve: {reason}"
            )
            cause = "A backend of the route is missing or not allowed, so requests to it fail."
        yield Finding(
            "httproute_not_accepted",
            "network",
            "broken",
            _ref(first, "httproute"),
            title,
            cause,
            "Fix what the condition's message says (parent, listener, allowed namespaces, or the backend Service).",
            f"kubectl -n {namespace(first)} describe httproute {name(first)}",
            _more([f"{namespace(r)}/{name(r)}: {reason}: {msg}" for r, msg in items], 4),
            affects=n,
            namespaces=sorted({namespace(r) for r, _ in items}),
        )


# ── the pod network ──────────────────────────────────────────────────────────


@check("network", needs=("daemonsets", "pods"), rank=20)
def network_daemonset_not_ready(snap: Snapshot):
    """CNI or kube-proxy DaemonSet pods not ready on some nodes (not counting nodes that are not reporting at all)."""
    nodes = _node_state(snap)
    owned: dict[tuple[str, str], list[dict]] = defaultdict(list)  # (namespace, DaemonSet) -> its pods
    for p in snap.get("pods"):
        if _terminal(p):
            continue
        for o in meta(p).get("ownerReferences") or []:
            if o.get("kind") == "DaemonSet":
                owned[(namespace(p), o.get("name") or "")].append(p)
    for ds in snap.get("daemonsets"):
        if not NETWORK_DS.fullmatch(name(ds)) or namespace(ds) not in NETWORK_NS:
            continue
        mine = owned.get(_key(ds), [])
        down = [
            p
            for p in mine
            if not ready(p)
            and not _leaving(p)
            and _settled(p, snap.now)
            and nodes.get(spec(p).get("nodeName") or "", "True") != "Unknown"
        ]
        if not down:
            continue
        total = max(int(status(ds).get("desiredNumberScheduled") or 0), len(mine))
        bad_nodes = sorted({spec(p).get("nodeName") or "?" for p in down})
        proxy = "kube-proxy" in name(ds)
        what = name(ds) if proxy else f"The pod network ({name(ds)})"
        where = (
            f"on all {total} nodes"
            if len(down) >= total
            else f"on {len(down)} of {total} nodes ({', '.join(bad_nodes[:3])}{'…' if len(bad_nodes) > 3 else ''})"
        )
        on_bad = [
            p
            for p in snap.get("pods")
            if spec(p).get("nodeName") in bad_nodes
            and not _terminal(p)
            and not any(o.get("kind") == "DaemonSet" for o in meta(p).get("ownerReferences") or [])
        ]
        # without the pod network a pod there cannot start or become ready: those pods are what this explains
        stranded = [] if proxy else [p for p in on_bad if not ready(p) and not _leaving(p)]
        why = [_why(snap, p, nodes) for p in down]
        yield Finding(
            "network_daemonset_not_ready",
            "network",
            "broken" if len(down) * 2 >= total else "at_risk",
            _ref(ds, "daemonset"),
            f"{what} is not ready {where}",
            (
                "Service addresses stop being programmed on those nodes, so new or changed Services fail from there."
                if proxy
                else "Pods starting on those nodes get no network (they stay in ContainerCreating) and the "
                "node's pods lose changes to their routes."
            ),
            f"Read why {name(down[0])} is not ready and fix that.",
            f"kubectl -n {namespace(ds)} describe pod {name(down[0])}",
            _more([f"{spec(p).get('nodeName') or '?'}: {w[1]}" for p, w in zip(down, why)], 4),
            since=min(_ready_at(p, snap.now) for p in down),
            affects=len(on_bad),
            covers={_pod_ref(p) for p in down} | {_pod_ref(p) for p in stranded},
        )


@check("network", needs=("pods", "events"), rank=20)
def pods_stuck_creating_sandbox(snap: Snapshot):
    """Pods stuck in ContainerCreating with FailedCreatePodSandBox: no IP to give, the CNI not ready, a secondary
    network that does not exist, the pause image not pullable. One finding per cause, with the nodes and pods as
    evidence."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for v in _sandbox_victims(snap):
        groups[v["cls"]].append(v)
    why = {
        "ip": (
            "no IP address could be assigned",
            "The pod network has no free IP for pods on those nodes (the node's pod "
            "range or, with a cloud VPC CNI, the subnet or the node's per-instance address limit is used up).",
            "Free or add IP addresses: on EKS check the subnet's free IPs and the node's ENI/IP limit (prefix "
            "delegation raises it); elsewhere check the node's pod CIDR.",
        ),
        "cni": (
            "the pod network (CNI) is not ready on their node",
            "The CNI agent on the node is not running or has no configuration yet, so no pod there can get a network.",
            "Check the CNI DaemonSet pod on those nodes (kube-system) and its log.",
        ),
        "nad": (
            "the NetworkAttachmentDefinition they name does not exist",
            "Multus cannot find a secondary network the pods ask for (the k8s.v1.cni.cncf.io/networks annotation); the "
            "plugin's message names it and its namespace.",
            "Create the NetworkAttachmentDefinition in the pods' namespace, or fix the name in their annotation.",
        ),
        "plugin": (
            "the CNI plugin refused to set up their network",
            "The CNI plugin was called and returned an error, which is quoted in the evidence; that message, not the "
            "agent's state, says why.",
            "Act on the plugin's message in the evidence, and read the plugin's own log on the node.",
        ),
        "image": (
            "the pause image cannot be pulled",
            "The container runtime cannot fetch the sandbox (pause) image, so no pod can start on the node.",
            "Make the pause image reachable (registry access or a mirror).",
        ),
        "other": (
            "their sandbox cannot be created",
            "The container runtime fails to create the pod sandbox.",
            "Read the event on one pod and the runtime's log on its node.",
        ),
    }
    for cls, vs in groups.items():
        n = len(vs)
        title_why, cause, step = why[cls]
        nodes = Counter(v["node"] for v in vs)
        first = vs[0]["pod"]
        said = _plugin_said(vs[0]["message"]) if cls in ("nad", "plugin", "cni") else _short(vs[0]["message"])
        yield Finding(
            "pods_stuck_creating_sandbox",
            "network",
            "broken",
            f"node/{next(iter(nodes))}" if len(nodes) == 1 else "pods/ContainerCreating",
            f"{n} pod{'s are' if n > 1 else ' is'} stuck in ContainerCreating because {title_why}",
            cause,
            step,
            f"kubectl -n {namespace(first)} describe pod {name(first)}",
            [
                said,
                "nodes: " + ", ".join(f"{k} ({c})" for k, c in nodes.most_common(4)),
                "pods: "
                + ", ".join(f"{namespace(v['pod'])}/{name(v['pod'])}" for v in vs[:3])
                + (f" and {n - 3} more" if n > 3 else ""),
            ],
            affects=n,
            covers={_pod_ref(v["pod"]) for v in vs},
        )


@check("network", metrics=("node_conntrack",))
def conntrack_near_full(snap: Snapshot):
    """Nodes whose connection-tracking table is nearly full (needs node_exporter). A full table drops packets."""
    mem = {name(n): (status(n).get("capacity") or {}).get("memory") for n in snap.get("nodes")}
    rows = []
    for labels, v in samples(snap, "node_conntrack"):
        node = labels.get("node") or (labels.get("instance") or "").rsplit(":", 1)[0]
        if node and v >= CONNTRACK_WARN:
            rows.append((v, node))
    if not rows:
        return
    rows.sort(reverse=True)
    top, node = rows[0]
    pct = round(top * 100)
    full = top >= CONNTRACK_FULL
    if len(rows) > 1:
        title = (
            f"The connection-tracking table is over {round(CONNTRACK_WARN * 100)}% full on {len(rows)} nodes "
            f"({node}: {pct}%)" + (": new connections are being dropped" if full else "")
        )
    elif full:
        title = f"The connection-tracking table is {pct}% full on {node}: new connections are dropped or reset"
    else:
        title = f"The connection-tracking table is {pct}% full on {node}: it drops connections once it is full"
    yield Finding(
        "conntrack_near_full",
        "network",
        "broken" if full else "at_risk",
        f"node/{node}",
        title,
        "The kernel tracks every connection in a table sized from the node's memory; when it is full, packets are "
        "dropped, which shows as timeouts and resets. Likely a pod with very many short connections (a proxy or "
        "aggregator) on a small node.",
        "Spread connection-heavy pods over larger nodes, or raise net.netfilter.nf_conntrack_max on these nodes.",
        f"kubectl get pods -A -o wide --field-selector spec.nodeName={node}",
        _more(
            [f"{n}: {round(v * 100)}% of nf_conntrack_max, node memory {mem.get(n) or 'unknown'}" for v, n in rows], 5
        ),
        affects=len(rows),
    )


@check("network", needs=("nodes",))
def node_network_unavailable(snap: Snapshot):
    """Nodes that report NetworkUnavailable (the cloud route or the CNI is not set up for them), after a few minutes."""
    groups: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for n in snap.get("nodes"):
        c = condition(n, "NetworkUnavailable")
        if c.get("status") == "True" and _age(n, snap.now) >= SETTLE:
            groups[c.get("reason") or "unknown"].append((n, c))
    for reason, items in groups.items():
        n = len(items)
        first, cond = items[0]
        yield Finding(
            "node_network_unavailable",
            "network",
            "broken",
            f"node/{name(first)}",
            (
                f"{n} nodes report NetworkUnavailable ({reason}): pods on them have no network"
                if n > 1
                else f"Node {name(first)} reports NetworkUnavailable ({reason}): pods on it have no network"
            ),
            "The node's pod network is not set up: the CNI has not reported ready on it, or the cloud route for "
            "its pod range was not created.",
            "Check the CNI pod on the node and, on a cloud, the route controller's events.",
            f"kubectl describe node {name(first)}",
            _more([f"{name(x)}: {_short(c.get('message') or reason, 140)}" for x, c in items], 4),
            affects=n,
        )


# ── NetworkPolicy ────────────────────────────────────────────────────────────


def _enforcers(snap: Snapshot) -> tuple[bool, bool]:
    """(a pod network DaemonSet is visible, one of them enforces NetworkPolicy). aws-node enforces only when its node
    agent runs with --enable-network-policy=true (the manifest ships it false); flannel and kube-proxy enforce
    nothing."""
    seen = enforcing = False
    for d in snap.get("daemonsets"):
        n = name(d)
        if not NETWORK_DS.fullmatch(n) or namespace(d) not in NETWORK_NS or n.endswith("kube-proxy"):
            continue
        seen = True
        if n == "aws-node":
            containers = ((spec(d).get("template") or {}).get("spec") or {}).get("containers") or []
            enforcing |= any("--enable-network-policy=true" in (c.get("args") or []) for c in containers)
        else:
            enforcing |= bool(ENFORCES.fullmatch(n))
    return seen, enforcing


def _denies_ingress(policies: list[dict], pod: dict) -> list[str] | None:
    """Names of the policies that deny all ingress to the pod, or None when it is not (provably) denied: some policy
    allows something, or none restricts ingress at all."""
    hit = []
    for pol in policies:
        sel = spec(pol).get("podSelector")
        if namespace(pol) != namespace(pod) or sel is None or not selects(sel, _labels(pod)):
            continue
        types = spec(pol).get("policyTypes") or ["Ingress"]
        if "Ingress" not in types:
            continue
        if spec(pol).get("ingress"):
            return None
        hit.append(name(pol))
    return hit or None


@check("network", needs=("networkpolicies", "services", "pods"))
def networkpolicy_blocks_service(snap: Snapshot):
    """A Service whose every pod is selected by NetworkPolicies that allow no ingress at all (and by none that does).
    Only reported where the CNI could enforce policies; host-network pods are not subject to them."""
    seen, enforcing = _enforcers(snap)
    if seen and not enforcing:
        return  # flannel, or aws-node without its policy agent: the objects are accepted and enforce nothing
    pods = _pod_index(snap)
    pols = defaultdict(list)
    for pol in snap.get("networkpolicies"):
        pols[namespace(pol)].append(pol)
    groups: dict[tuple, list[tuple[dict, list[dict]]]] = defaultdict(list)
    for svc in snap.get("services"):
        if not _plain(svc, snap.now):
            continue
        backing = [p for p in pods.match(namespace(svc), spec(svc)["selector"]) if not _leaving(p)]
        if not backing or any(spec(p).get("hostNetwork") for p in backing):
            continue
        hits = [_denies_ingress(pols.get(namespace(svc), []), p) for p in backing]
        if all(hits):
            groups[(namespace(svc), tuple(sorted({n for h in hits for n in h})))].append((svc, backing))
    for (ns, names), rows in groups.items():
        svcs = [r[0] for r in rows]
        first = svcs[0]
        yield Finding(
            "networkpolicy_blocks_service",
            "network",
            "at_risk",  # never "broken": whether it is enforced, and meant, cannot be read from the cluster
            _ref(first, "service"),
            f"NetworkPolicy {', '.join(names)} blocks all incoming traffic to Service {ns}/{name(first)}"
            + (f" and {len(svcs) - 1} more" if len(svcs) > 1 else ""),
            "Every pod behind the Service is selected by policies that list no ingress rule, so likely nothing can "
            "connect to it (this holds if the CNI enforces NetworkPolicy and none of the CNI's own policy kinds does).",
            "Add an ingress rule to the policy (or a policy) that allows the clients of this Service.",
            f"kubectl -n {ns} get networkpolicy {names[0]} -o yaml",
            [f"policy {n}: podSelector selects the Service's pods, no ingress rules" for n in names[:3]]
            + [
                f"Services: {', '.join(name(s) for s in svcs[:4])}"
                + (f" and {len(svcs) - 4} more" if len(svcs) > 4 else "")
            ],
            affects=len(svcs),
            namespaces=[ns],
            covers={_pod_ref(p) for r in rows for p in r[1]},
        )


# ── LoadBalancer ─────────────────────────────────────────────────────────────


@check("network", needs=("services", "events"))
def loadbalancer_pending(snap: Snapshot):
    """LoadBalancer Services with no address: failed (an error event says why) or with nothing provisioning them."""
    failed, silent = [], []
    for svc in snap.get("services"):
        sp = spec(svc)
        if sp.get("type") != "LoadBalancer" or (status(svc).get("loadBalancer") or {}).get("ingress"):
            continue
        age = _age(svc, snap.now)
        evs = [
            e
            for e in events_about(
                snap, kind="Service", name=name(svc), namespace=namespace(svc), reasons=LB_FAIL_REASONS
            )
            if e.get("type") != "Normal"
        ]
        if evs and age >= LB_WAIT:
            failed.append((svc, str(evs[0].get("message") or evs[0].get("note") or "")))
        elif not evs and age >= LB_SILENT and not sp.get("loadBalancerClass"):
            silent.append(svc)
    if failed:
        svc, msg = failed[0]
        n = len(failed)
        yield Finding(
            "loadbalancer_pending",
            "network",
            "broken",
            _ref(svc, "service"),
            (
                f"LoadBalancer Service {namespace(svc)}/{name(svc)} has no address: {_short(msg, 90)}"
                if n == 1
                else f"{n} LoadBalancer Services have no address: {_short(msg, 90)}"
            ),
            "The cloud provider or load balancer controller tried to create the load balancer and failed, so the "
            "Service has no external address.",
            "Fix what the event says (subnets, quota, permissions, annotations) and the controller retries.",
            f"kubectl -n {namespace(svc)} describe service {name(svc)}",
            _more([f"{namespace(s)}/{name(s)}: {_short(m, 160)}" for s, m in failed], 4),
            affects=n,
            namespaces=sorted({namespace(s) for s, _ in failed}),
        )
    if silent:
        svc = silent[0]
        yield Finding(
            "loadbalancer_pending",
            "network",
            "notice",
            _ref(svc, "service"),
            (
                f"LoadBalancer Service {namespace(svc)}/{name(svc)} still has no address after "
                f"{_dur(_age(svc, snap.now))}"
                if len(silent) == 1
                else f"{len(silent)} LoadBalancer Services have had no address for over {LB_SILENT // 60} min"
            ),
            "Nothing has recorded an attempt to create it; likely nothing in this cluster provisions load balancers "
            "(bare metal, kind and minikube need MetalLB, cloud-provider-kind or `minikube tunnel`).",
            "Install a load balancer provider, or use NodePort or an Ingress.",
            f"kubectl -n {namespace(svc)} describe service {name(svc)}",
            _more([f"{namespace(s)}/{name(s)}" for s in silent], 4),
            affects=len(silent),
            namespaces=sorted({namespace(s) for s in silent}),
        )


# ── Calico ────────────────────────────────────────────────────────────────

_TOKEN = re.compile(r"""\s*(?:(\|\||&&|==|!=|!|[(){},])|'([^']*)'|"([^"]*)"|([A-Za-z0-9_./-]+))""")


def calico_selects(selector: str, labels: dict) -> bool:
    """Calico's own selector language, over a node's labels. Raises NotChecked for what it can't read: a guess here
    would call a working network broken."""
    tokens, at = [], 0  # (kind, text): "op", "str" or "word"
    text = (selector or "").strip()
    while at < len(text):
        m = _TOKEN.match(text, at)
        if not m:
            raise NotChecked(f"a Calico selector could not be read: {_short(selector, 80)}")
        op, one, two, word = m.groups()
        tokens.append(("op", op) if op else ("word", word) if word is not None else ("str", one if one is not None else two))
        at = m.end()
    if not tokens:
        return True
    pos = 0

    def peek(*want: str) -> bool:
        return pos < len(tokens) and tokens[pos][0] != "str" and tokens[pos][1] in want

    def take(kind: str, *want: str) -> str:
        nonlocal pos
        if pos >= len(tokens) or tokens[pos][0] != kind or (want and tokens[pos][1] not in want):
            raise NotChecked(f"a Calico selector could not be read: {_short(selector, 80)}")
        pos += 1
        return tokens[pos - 1][1]

    def either() -> bool:
        got = both()
        while peek("||"):
            take("op")
            got = both() or got
        return got

    def both() -> bool:
        got = one_term()
        while peek("&&"):
            take("op")
            got = one_term() and got
        return got

    def one_term() -> bool:
        if peek("!"):
            take("op")
            return not one_term()
        if peek("("):
            take("op")
            got = either()
            take("op", ")")
            return got
        key = take("word")
        if key in ("all", "global", "has") and peek("("):
            take("op")
            label = take("word") if key == "has" else ""
            take("op", ")")
            return label in labels if key == "has" else key == "all"
        have = labels.get(key)
        if peek("==", "!="):
            same = take("op") == "=="
            return (have == take("str")) is same
        verb = take("word", "in", "not", "contains", "starts", "ends")
        if verb in ("in", "not"):
            if verb == "not":
                take("word", "in")
            take("op", "{")
            values = []
            while not peek("}"):
                values.append(take("str"))
                if peek(","):
                    take("op")
            take("op", "}")
            return (have in values) is (verb == "in")
        if verb in ("starts", "ends"):
            take("word", "with")
        want = take("str")
        return have is not None and (want in have if verb == "contains" else
                                     have.startswith(want) if verb == "starts" else have.endswith(want))

    result = either()
    if pos != len(tokens):
        raise NotChecked(f"a Calico selector could not be read: {_short(selector, 80)}")
    return result


def _calico_backend(snap: Snapshot, agent: dict) -> str:
    """CALICO_NETWORKING_BACKEND of a calico-node pod ("bird", "vxlan", "none"), or "" when it can't be told."""
    for c in spec(agent).get("containers") or []:
        for e in c.get("env") or []:
            if e.get("name") != "CALICO_NETWORKING_BACKEND":
                continue
            ref = (e.get("valueFrom") or {}).get("configMapKeyRef")
            if not ref:
                return e.get("value") or ""
            return next((str((m.get("data") or {}).get(ref.get("key")) or "") for m in snap.get("configmaps")
                         if name(m) == ref.get("name") and namespace(m) == namespace(agent)), "")
    return ""


def _host(peer_ip: str) -> str:
    """The address of a BGPPeer's peerIP, without its port."""
    if peer_ip.startswith("["):
        return peer_ip[1:].partition("]")[0]
    return peer_ip.partition(":")[0] if peer_ip.count(":") == 1 else peer_ip


def _addresses(node: dict) -> list[str]:
    notes = meta(node).get("annotations") or {}
    own = [str(notes.get(f"projectcalico.org/{k}") or "").partition("/")[0] for k in ("IPv4Address", "IPv6Address")]
    return [a for a in own + [a.get("address") for a in status(node).get("addresses") or []
                              if a.get("type") == "InternalIP"] if a]


@check("network", needs=("nodes", "pods"), rank=20)
def calico_nodes_without_peers(snap: Snapshot):
    """Calico nodes whose pods cannot reach the rest of the cluster."""
    mine = [p for p in snap.get("pods") if name(p).startswith("calico-node-")]
    agents = {spec(p)["nodeName"]: p for p in mine if spec(p).get("nodeName")}
    unread = [k for k in ("bgpconfigurations", "bgppeers", "ippools") if k not in snap.objects]
    if unread:  # worth saying only where Calico runs: most clusters don't have these, and may refuse to say so
        if mine:
            raise NotChecked("; ".join(f"Calico's {k}: {snap.missing.get(k, 'not read')}" for k in unread))
        return
    config = next((c for c in snap.get("bgpconfigurations") if name(c) == "default"), None)
    ours = [n for n in snap.get("nodes") if name(n) in agents]
    nodes = {name(n): _labels(n) for n in ours}
    if config is None or spec(config).get("nodeToNodeMeshEnabled") is not False or len(nodes) < 2:
        return  # no Calico here, or every node talks to every other
    if any(_calico_backend(snap, p) not in ("", "bird") for p in agents.values()):
        return
    pools = [p for p in snap.get("ippools") if not spec(p).get("disabled")
             and "Workload" in (spec(p).get("allowedUses") or ["Workload"])]
    if not pools or all((spec(p).get("vxlanMode") or "Never") != "Never" for p in pools):
        return
    served: set[str] = set()
    at = {a: name(n) for n in ours for a in _addresses(n)}
    empty = []  # (peer, the nodes it should have served, its selector)
    for p in snap.get("bgppeers"):
        sp = spec(p)
        here = {n for n, lab in nodes.items() if (n == sp["node"] if sp.get("node") else
                                                   calico_selects(sp.get("nodeSelector") or "", lab))}
        if sp.get("peerIP"):
            served |= here
            other = at.get(_host(str(sp["peerIP"])))
            if other and sp.get("reversePeering") != "Manual" and here - {other}:
                served.add(other)
        elif sp.get("peerSelector"):
            there = {n for n, lab in nodes.items() if calico_selects(sp["peerSelector"], lab)}
            if not there:
                empty.append((p, here, sp["peerSelector"]))
            for a in here:
                if there - {a}:
                    served |= {a} | (there - {a})
    alone = sorted(set(nodes) - served)
    if not alone:
        return
    blamed = next(((p, sel) for p, here, sel in empty if here & set(alone)), empty[0][::2] if empty else None)
    everyone = len(alone) == len(nodes)
    who = "any other node" if everyone else f"the rest of the cluster from {', '.join(alone[:4])}" + (
        f" and {len(alone) - 4} more" if len(alone) > 4 else "")
    cause = ("Calico's node-to-node mesh is off, so nodes learn each other's routes only from the peers set in BGPPeer, and "
             + ("no node has one." if everyone else f"{len(alone)} of {len(nodes)} nodes have none."))
    step = "Give these nodes a peer: label a route reflector so a BGPPeer selects it, or turn the node-to-node mesh back on."
    if blamed:
        cause += f" BGPPeer {name(blamed[0])} looks for route reflectors with `{_short(blamed[1], 120)}`, and no node matches."
        step = f"Label the route reflector nodes so they match again, or correct the peerSelector of BGPPeer {name(blamed[0])}."
        if "node-role.kubernetes.io/master" in blamed[1]:
            cause += " kubeadm removed the label node-role.kubernetes.io/master from control plane nodes in Kubernetes 1.24."
            stale = [name(p) for p, _, sel in empty if "node-role.kubernetes.io/master" in sel]
            step = ("Put the label node-role.kubernetes.io/master back on the route reflector nodes to restore traffic, then "
                    f"change BGPPeer {' and '.join(stale)} to select node-role.kubernetes.io/control-plane.")
    yield Finding(
        "calico_nodes_without_peers",
        "network",
        "broken",
        f"bgppeer/{name(blamed[0])}" if blamed else "bgpconfiguration/default",
        "Pods cannot reach pods on " + who if everyone else f"Pods cannot reach {who}",
        cause,
        step,
        f"kubectl get bgppeers.crd.projectcalico.org {name(blamed[0])} -o yaml" if blamed else
        "kubectl get bgppeers.crd.projectcalico.org -o yaml",
        _more(["nodeToNodeMeshEnabled: false"] + [f"BGPPeer {name(p)}: peerSelector {_short(sel, 100)} matches no node"
                                                  for p, _, sel in empty] + [f"{n}: no peer" for n in alone], 5),
        affects=len(alone),
    )
