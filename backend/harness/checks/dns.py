"""Cluster DNS: CoreDNS or kube-dns, the Service in front of it, NodeLocal DNS, and what the DNS metrics say.

When these fail, everything that looks up a name fails with them, so they say so first and point at the pods.
"""

from __future__ import annotations

import re
from collections import Counter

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

SETTLE = 300  # seconds a new pod or Service gets before it is called stuck
RECENT = 3600  # how far back a restart still says something about now
DEFAULT_LIMIT_MI = 170  # the memory limit CoreDNS ships with: much less, and a burst of queries kills it
# What CoreDNS's loop plugin prints before it exits, whichever way it reaches us (container status or event)
LOOP = re.compile(r"plugin/loop|Loop \(\S+ -> \S+\) detected for zone", re.I)
CRASH_WAITING = {"CrashLoopBackOff", "Error", "RunContainerError", "CreateContainerError", "CreateContainerConfigError"}
_DNS_NAME = re.compile(r"(rke2-)?(coredns|kube-dns)-[a-z0-9]")
OPENSHIFT_DNS = "dns.operator.openshift.io/daemonset-dns"  # on the pods of openshift-dns (cluster-dns-operator)
LOOP_RUN = 600  # a container that lived this long before it stopped did not crash-loop
MIN_QPS = 1.0  # below this many queries a second a rate or a percentile is a handful of queries
BUSY_QPS = 5.0  # an outage is only called one from a ratio when this much traffic stands under it


# ── reading DNS objects ──────────────────────────────────────────────────────


def _short(text, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _age(o: dict, now: float) -> float:
    """Seconds since creation; 0 when unknown, so an object without a date is never called stuck."""
    return max(0.0, now - (ts(meta(o).get("creationTimestamp")) or now))


def _labels(o: dict) -> dict:
    return meta(o).get("labels") or {}


def _live(pod: dict) -> bool:
    """A pod that is still meant to run: not finished (evicted leftovers stay as Failed) and not being deleted."""
    return status(pod).get("phase") not in ("Succeeded", "Failed") and not meta(pod).get("deletionTimestamp")


def _is_dns_pod(p: dict) -> bool:
    n = name(p)
    if namespace(p) == "kube-system":
        return _labels(p).get("k8s-app") == "kube-dns" or bool(_DNS_NAME.match(n) and "autoscaler" not in n)
    return namespace(p) == "openshift-dns" and (OPENSHIFT_DNS in _labels(p) or n.startswith("dns-default-"))


def _dns_pods(snap: Snapshot) -> list[dict]:
    return [p for p in snap.get("pods") if _live(p) and _is_dns_pod(p)]


def _dns_deployments(snap: Snapshot) -> list[dict]:
    return [
        d
        for d in snap.get("deployments")
        if namespace(d) == "kube-system"
        and "autoscaler" not in name(d)
        and (_labels(d).get("k8s-app") == "kube-dns" or _DNS_NAME.match(name(d) + "-x"))
    ]


def _dns_services(snap: Snapshot) -> list[dict]:
    return [
        s
        for s in snap.get("services")
        if (namespace(s) == "kube-system" and (name(s) == "kube-dns" or _labels(s).get("k8s-app") == "kube-dns"))
        or (namespace(s) == "openshift-dns" and name(s) == "dns-default")
    ]


def _recognised(snap: Snapshot) -> bool:
    return bool(_dns_pods(snap) or _dns_deployments(snap) or _dns_services(snap))


def _need_dns(snap: Snapshot) -> None:
    """No DNS workload recognised: the checks cannot tell a healthy cluster from one whose DNS they cannot see."""
    if not _recognised(snap):
        raise NotChecked(
            "no CoreDNS, kube-dns or OpenShift DNS workload was recognised (looked in kube-system and openshift-dns)"
        )


def _gke(snap: Snapshot) -> bool:
    """GKE: its version string says so, and so do its nodes."""
    return "-gke." in (snap.version or "") or any(
        any(k.startswith("cloud.google.com/gke-") for k in _labels(n))
        or "-gke." in str((status(n).get("nodeInfo") or {}).get("kubeletVersion") or "")
        or name(n).startswith("gke-")
        for n in snap.get("nodes")
    )


def _ref(pod: dict) -> str:
    return f"{namespace(pod)}/pod/{name(pod)}"


def _flavour(pods: list[dict]) -> str:
    return "kube-dns" if pods and all(name(p).startswith("kube-dns") for p in pods) else "CoreDNS"


def _owner(pod: dict) -> str:
    ns = namespace(pod) or "kube-system"
    for o in meta(pod).get("ownerReferences") or []:
        if o.get("kind") == "ReplicaSet" and o.get("name"):
            return f"{ns}/deployment/{o['name'].rsplit('-', 1)[0]}"
        if o.get("kind") and o.get("name"):
            return f"{ns}/{o['kind'].lower()}/{o['name']}"
    return f"{ns}/pod/{name(pod)}"


def _more(lines: list[str], limit: int) -> list[str]:
    """The first ``limit`` lines, and how many more there are when some are cut."""
    return lines[:limit] + ([f"{len(lines) - limit} more"] if len(lines) > limit else [])


def _mi(quantity) -> float | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([A-Za-z]*)", str(quantity or "").strip())
    if not m:
        return None
    unit = {
        "": 1 / 2**20,
        "Ki": 1 / 1024,
        "Mi": 1,
        "Gi": 1024,
        "Ti": 1024**2,
        "k": 1e3 / 2**20,
        "K": 1e3 / 2**20,
        "M": 1e6 / 2**20,
        "G": 1e9 / 2**20,
    }.get(m.group(2))
    return float(m.group(1)) * unit if unit is not None else None


def _limit(pod: dict, container: str = "") -> str:
    """The memory limit as written ("100Mi"), of the named container or the first that has one."""
    for c in spec(pod).get("containers") or []:
        lim = ((c.get("resources") or {}).get("limits") or {}).get("memory")
        if lim and (not container or c.get("name") == container):
            return str(lim)
    return ""


def _everyone(snap: Snapshot, dns_pods: list[dict]) -> int:
    """How many other pods lose name lookups with DNS: all of them."""
    return max(0, len(snap.get("pods")) - len(dns_pods))


def _trouble(pod: dict, now: float) -> dict | None:
    """What is wrong with one DNS pod: {"kind", "down", "line", "since"}, or None when it is fine. "down": it is not
    serving. Young pods get time; an old restart after a node reboot is not trouble."""
    st = status(pod)
    css = st.get("containerStatuses") or []
    age = _age(pod, now)
    restarts = sum(int(cs.get("restartCount") or 0) for cs in css)
    lim = _limit(pod)
    waiting = next((w for cs in css if (w := (cs.get("state") or {}).get("waiting")) and w.get("reason")), {})
    last = next(
        (
            (cs.get("lastState") or {}).get("terminated") or (cs.get("state") or {}).get("terminated") or {}
            for cs in css
            if (cs.get("lastState") or {}).get("terminated") or (cs.get("state") or {}).get("terminated")
        ),
        {},
    )
    finished = ts(last.get("finishedAt"))
    ago = f"{max(1, round((now - finished) / 60))} min ago" if finished else "earlier"
    oomed = last.get("reason") == "OOMKilled"
    code = f", exit code {last['exitCode']}" if last.get("exitCode") is not None else ""
    ready_at = ts(condition(pod, "Ready").get("lastTransitionTime")) or ts(meta(pod).get("creationTimestamp")) or now
    base = {"since": ready_at}
    if ready(pod):
        if oomed and restarts >= 1 and finished and now - finished <= RECENT:
            return {
                **base,
                "kind": "OOMKilled",
                "down": False,
                "line": f"{name(pod)}: was OOMKilled {ago}, {restarts} restart(s), memory limit {lim or 'unknown'}",
            }
        started = ts(last.get("startedAt"))
        lived = finished - started if finished and started else None
        # restartCount is the container's whole life (a node reboot adds one): a loop shows as short runs, lately
        if restarts >= 3 and finished and now - finished <= RECENT and lived is not None and lived < LOOP_RUN:
            return {
                **base,
                "kind": "restarting",
                "down": False,
                "line": f"{name(pod)}: {restarts} restarts, the last run lasted {round(lived)}s and ended {ago} "
                f"({last.get('reason') or 'exited'}{code})",
            }
        return None
    if st.get("phase") == "Pending" and condition(pod, "PodScheduled").get("reason") == "Unschedulable":
        if age < SETTLE:
            return None
        return {
            **base,
            "kind": "unschedulable",
            "down": True,
            "line": f"{name(pod)}: not scheduled: {_short(condition(pod, 'PodScheduled').get('message'), 160)}",
        }
    if oomed and restarts >= 1:
        return {
            **base,
            "kind": "OOMKilled",
            "down": True,
            "line": f"{name(pod)}: OOMKilled (exit 137) {restarts} restart(s), last {ago}, memory limit "
            f"{lim or 'unknown'}",
        }
    if waiting.get("reason") in CRASH_WAITING and (restarts >= 2 or age >= SETTLE):
        said = last.get("message") or waiting.get("message") or ""
        return {
            **base,
            "kind": "crash-looping",
            "down": True,
            "line": f"{name(pod)}: {waiting['reason']}, {restarts} restart(s), last {last.get('reason') or 'exit'}"
            f"{code}" + (f": {_short(said, 120)}" if said else ""),
        }
    if waiting.get("reason") in ("ImagePullBackOff", "ErrImagePull") and age >= SETTLE:
        return {
            **base,
            "kind": "unable to pull its image",
            "down": True,
            "line": f"{name(pod)}: {waiting['reason']}: {_short(waiting.get('message'), 140)}",
        }
    if age >= SETTLE and now - ready_at >= SETTLE and st.get("phase") in (None, "Running", "Pending"):
        return {
            **base,
            "kind": "not ready",
            "down": True,
            "line": f"{name(pod)}: {st.get('phase') or 'Running'} but not ready for {round((now - ready_at) / 60)} min",
        }
    return None


def _loop_blob(snap: Snapshot, pod: dict) -> str:
    parts = []
    for cs in status(pod).get("containerStatuses") or []:
        for state in (cs.get("state") or {}, cs.get("lastState") or {}):
            for key in ("waiting", "terminated"):
                parts.append(str((state.get(key) or {}).get("message") or ""))
    for e in events_about(snap, kind="Pod", name=name(pod), namespace=namespace(pod)):
        parts.append(str(e.get("message") or e.get("note") or ""))
    return " ".join(parts)


def _loops(snap: Snapshot, pods: list[dict]) -> dict[str, str]:
    """Pod name -> the line that shows a forwarding loop, for DNS pods that are not ready."""
    out = {}
    for p in pods:
        if ready(p):
            continue
        m = LOOP.search(blob := _loop_blob(snap, p))
        if m:
            at = blob.rfind("[", 0, m.start()) if blob[: m.start()].count("[") else m.start()
            out[name(p)] = _short(blob[max(at, 0) :], 200)
    return out


# ── the checks ───────────────────────────────────────────────────────────────


@check("dns", needs=("pods",), rank=20)
def dns_pods_down(snap: Snapshot):
    """CoreDNS or kube-dns pods that are down, crash-looping or OOMKilled; also DNS scaled to zero or without pods.
    A pod stopped by a forwarding loop belongs to dns_forwarding_loop."""
    _need_dns(snap)
    pods = _dns_pods(snap)
    if not pods:
        yield from _no_dns_pods(snap)
        return
    loops = _loops(snap, pods)
    troubles = {name(p): t for p in pods if (t := _trouble(p, snap.now))}
    down = [p for p in pods if (troubles.get(name(p)) or {}).get("down") and name(p) not in loops]
    risky = [p for p in pods if troubles.get(name(p)) and not troubles[name(p)]["down"]]
    if not down and not risky:
        return
    total = len(pods)
    flavour = _flavour(pods)
    shown = down or risky
    kinds = Counter(troubles[name(p)]["kind"] for p in shown)
    kind = next(iter(kinds)) if len(kinds) == 1 else "failing (" + ", ".join(kinds) + ")"
    first = name(shown[0])
    ns = namespace(shown[0])
    lim = next((_limit(p) for p in shown if _limit(p)), "")
    low = (_mi(lim) or DEFAULT_LIMIT_MI) < DEFAULT_LIMIT_MI
    serving = total - len(down) - len(loops)
    if down:
        if serving <= 0:
            severity = "broken"
            title = (
                f"Cluster DNS is down: the only {flavour} pod is {kind}"
                if total == 1
                else f"Cluster DNS is down: {'both' if total == 2 else f'all {total}'} {flavour} pods are {kind}"
            )
        else:
            severity = "at_risk"
            title = f"Cluster DNS is partly down: {len(down)} of {total} {flavour} pods are {kind}"
    else:
        severity = "at_risk"
        title = f"{flavour} keeps restarting: " + (
            f"{first} was OOMKilled recently"
            if "OOMKilled" in kinds
            else f"{len(risky)} of {total} pods restarted several times"
        )
    parts = []
    if "OOMKilled" in kinds:
        parts.append(
            "likely out of memory under query load: every restart meets the same load again, so it is killed "
            f"again (memory limit {lim or 'unknown'}"
            + (f", below the {DEFAULT_LIMIT_MI}Mi CoreDNS ships with)" if low else ")")
        )
    if "crash-looping" in kinds:
        parts.append("the container keeps exiting; its previous log says why")
    if "unschedulable" in kinds:
        parts.append("the scheduler cannot place the pod, so capacity for DNS is lost")
    if "unable to pull its image" in kinds:
        parts.append("the image cannot be pulled")
    if "not ready" in kinds:
        parts.append("the pods are running but not ready, so they take no traffic; likely a readiness probe is failing")
    if "restarting" in kinds:
        parts.append("the pod keeps restarting after short runs and is serving only between restarts")
    cause = "; ".join(parts) + ("." if parts else "")
    if severity == "broken":
        cause += " While none is serving, every name lookup in the cluster fails."
    elif serving - len(risky) > 0 or (down and serving > 0):
        cause += " The other pods still answer, with less capacity and no spare."
    if "OOMKilled" in kinds:
        step = (
            f"Raise the memory limit of the {_owner(shown[0]).rsplit('/', 1)[-1]} workload (now {lim or 'unset'}) "
            "and find which clients flood DNS."
        )
        command = f"kubectl -n {ns} describe pod {first}"
    elif "unschedulable" in kinds:
        step = "Free capacity or fix the scheduling constraint named in the evidence so a DNS pod can start."
        command = f"kubectl -n {ns} describe pod {first}"
    else:
        step = f"Read why {first} fails and fix that."
        command = (
            f"kubectl -n {ns} logs {first} --previous"
            if "crash-looping" in kinds
            else f"kubectl -n {ns} describe pod {first}"
        )
    since = min((troubles[name(p)]["since"] for p in shown), default=None)
    yield Finding(
        "dns_pods_down",
        "dns",
        severity,
        _owner(shown[0]),
        title,
        cause,
        step,
        command,
        _more([troubles[name(p)]["line"] for p in shown], 4),
        since=since,
        affects=_everyone(snap, pods) if severity == "broken" else 0,
        covers={_ref(p) for p in shown},
    )


def _no_dns_pods(snap: Snapshot):
    """DNS workloads that exist but have no pod: scaled to zero (on GKE a documented way to hand DNS to Cloud DNS), or
    wanting pods and not getting them."""
    for d in _dns_deployments(snap):
        want = spec(d).get("replicas")
        created = ts(meta(d).get("creationTimestamp"))
        if want is None or (created and snap.now - created < SETTLE):
            continue
        flavour = name(d)
        ref = f"kube-system/deployment/{name(d)}"
        if want == 0 and _gke(snap):
            yield Finding(
                "dns_pods_down",
                "dns",
                "notice",
                ref,
                f"The {flavour} Deployment is scaled to 0: fine if Cloud DNS serves this cluster, DNS is down if not",
                "GKE documents scaling kube-dns to zero once Cloud DNS for GKE answers the cluster's lookups; the API "
                "cannot show which resolver the pods use, so this is only worth a look.",
                "Confirm the cluster uses Cloud DNS for GKE; if it does not, scale kube-dns back up.",
                f"kubectl -n kube-system get deployment {name(d)} -o wide",
                [f"spec.replicas = 0 on a GKE cluster ({snap.version or 'GKE nodes'})"],
                covers={ref},
                affects=0,
            )
        elif want == 0:
            yield Finding(
                "dns_pods_down",
                "dns",
                "broken",
                ref,
                f"Cluster DNS is down: the {flavour} Deployment is scaled to 0",
                "No DNS pod is running, so every name lookup in the cluster fails.",
                f"Scale the {flavour} Deployment back up (usually 2 replicas), and find out who scaled it down.",
                f"kubectl -n kube-system get deployment {name(d)} -o wide",
                [f"spec.replicas = 0, ready replicas {status(d).get('readyReplicas') or 0}"],
                affects=len(snap.get("pods")),
                covers={ref},
            )
        else:
            yield Finding(
                "dns_pods_down",
                "dns",
                "broken",
                ref,
                f"Cluster DNS is down: there are no DNS pods although {flavour} wants {want}",
                "The Deployment has no live pod, so no name lookup in the cluster is answered; likely its "
                "ReplicaSet cannot create pods (quota, admission webhook) or they were all evicted.",
                f"Look at the {flavour} ReplicaSet's events for why no pod was created.",
                f"kubectl -n kube-system describe deployment {name(d)}",
                [f"spec.replicas = {want}, ready replicas {status(d).get('readyReplicas') or 0}, 0 DNS pods exist"],
                affects=len(snap.get("pods")),
                covers={ref},
            )


@check("dns", needs=("services", "endpointslices", "pods"))
def dns_service_no_endpoints(snap: Snapshot):
    """The DNS Service (kube-dns, or dns-default on OpenShift) has no ready endpoints although DNS pods are meant to
    back it. When the pods are the problem, dns_pods_down says so; this one speaks when the pods look fine or the
    Service selects the wrong ones."""
    _need_dns(snap)
    for svc in _dns_services(snap):
        sel = spec(svc).get("selector")
        ns = namespace(svc)
        if not sel or _age(svc, snap.now) < SETTLE:
            continue
        slices = [
            s
            for s in snap.get("endpointslices")
            if namespace(s) == ns and _labels(s).get("kubernetes.io/service-name") == name(svc)
        ]
        if any((e.get("conditions") or {}).get("ready") is not False for s in slices for e in s.get("endpoints") or []):
            continue
        backing = [p for p in snap.get("pods") if namespace(p) == ns and _live(p) and selects(sel, _labels(p))]
        ref = f"{ns}/service/{name(svc)}"
        want = ",".join(f"{k}={v}" for k, v in sel.items())
        command = f"kubectl -n {ns} get endpointslices -l kubernetes.io/service-name={name(svc)}"
        if backing:
            if not any(ready(p) for p in backing):
                continue  # the pods are what is wrong: dns_pods_down
            if any(_ready_for(p, snap.now) < SETTLE for p in backing if ready(p)):
                continue
            yield Finding(
                "dns_service_no_endpoints",
                "dns",
                "broken",
                ref,
                f"The {name(svc)} Service has no endpoints although {len(backing)} DNS pods are Ready",
                "Lookups go to the Service address, so none is answered although the pods are Ready; likely the "
                "endpoint controller is stuck or the endpoints were cleared.",
                "Check the EndpointSlices of the Service and the kube-controller-manager.",
                command,
                [f"{len(backing)} pods match selector {want} and are Ready, 0 ready endpoints"],
                affects=len(snap.get("pods")),
                covers={_ref(p) for p in backing},
            )
        elif _dns_pods(snap):
            carried = sorted(
                {
                    f"{k}={v}"
                    for p in _dns_pods(snap)
                    for k, v in _labels(p).items()
                    if k.endswith("k8s-app") or k == OPENSHIFT_DNS
                }
            )
            yield Finding(
                "dns_service_no_endpoints",
                "dns",
                "broken",
                ref,
                f"Cluster DNS is down: the {name(svc)} Service selects no DNS pods",
                "The Service selector does not match the labels the DNS pods carry, so it has no endpoints and "
                "every name lookup fails; likely the labels or the selector were changed.",
                f"Make the Service selector and the DNS pods' labels agree (selector is {want}).",
                command,
                [f"selector {want}", "DNS pods carry " + (", ".join(carried) or "no DNS label")],
                affects=len(snap.get("pods")),
                covers={_ref(p) for p in _dns_pods(snap)},
            )


def _ready_for(pod: dict, now: float) -> float:
    return now - (ts(condition(pod, "Ready").get("lastTransitionTime")) or now)


@check("dns", needs=("pods",), metrics=("pod_memory_of_limit",))
def dns_memory_near_limit(snap: Snapshot):
    """DNS pods using over 90% of their memory limit: the next burst of queries kills them (needs Prometheus)."""
    pods = {(namespace(p), name(p)): p for p in _dns_pods(snap)}
    rows = []
    for labels, v in samples(snap, "pod_memory_of_limit"):
        p = pods.get((labels.get("namespace", ""), labels.get("pod", "")))
        if p is None or v < 0.9:
            continue
        t = _trouble(p, snap.now)
        if t and t["kind"] == "OOMKilled":
            continue  # already dying of it: dns_pods_down
        rows.append((v, p, labels.get("container", "")))
    if not rows:
        return
    rows.sort(key=lambda r: -r[0])
    v, p, container = rows[0]
    lim = _limit(p, container) or _limit(p)
    flavour = _flavour(list(pods.values()))
    title = (
        f"{flavour} is close to its memory limit: {name(p)} uses {round(v * 100)}% of {lim or 'its limit'}"
        if len(rows) == 1
        else f"{flavour} is close to its memory limit: {len(rows)} pods use over 90% of it"
    )
    yield Finding(
        "dns_memory_near_limit",
        "dns",
        "at_risk",
        _owner(p),
        title,
        "A burst of DNS queries (a retry storm, an application without DNS caching) grows CoreDNS's memory, "
        "so the pod is likely OOMKilled next, and the others follow because they get its traffic.",
        "Raise the DNS memory limit before it is hit, and look for the clients that send the most queries.",
        f"kubectl -n {namespace(p)} top pod -l k8s-app=kube-dns",
        _more([f"{name(q)}: {round(x * 100)}% of {_limit(q, c) or _limit(q) or 'its limit'}" for x, q, c in rows], 5),
        covers={_ref(q) for _, q, _ in rows},
    )


@check("dns", needs=("pods", "nodes", "deployments"))
def dns_single_replica(snap: Snapshot):
    """One DNS pod on a cluster of several nodes: draining or losing that node cuts DNS (a notice at most)."""
    pods = _dns_pods(snap)
    deploys = _dns_deployments(snap)
    if len(pods) != 1 or len(deploys) != 1 or spec(deploys[0]).get("replicas") != 1 or len(snap.get("nodes")) < 2:
        return
    if any(
        "autoscaler" in name(d) and "dns" in name(d) for d in snap.get("deployments") if namespace(d) == "kube-system"
    ):
        return
    p = pods[0]
    if not ready(p) or _age(p, snap.now) < SETTLE:
        return
    n = len(snap.get("nodes"))
    yield Finding(
        "dns_single_replica",
        "dns",
        "notice",
        _owner(p),
        f"Cluster DNS has a single {_flavour(pods)} pod across {n} nodes: draining or losing its node cuts DNS",
        "With one replica every restart, eviction or node drain is a short cluster-wide DNS outage.",
        f"Run at least 2 replicas of the {name(deploys[0])} Deployment, spread across nodes.",
        f"kubectl -n kube-system get deployment {name(deploys[0])}",
        [f"1 DNS pod ({name(p)} on {spec(p).get('nodeName') or 'a node'}), {n} nodes"],
        covers={_ref(p)},
    )


def _percent(v: float) -> str:
    return f"{v * 100:.0f}%" if v >= 0.1 else f"{v * 100:.1f}%".replace(".0%", "%")


@check("dns", metrics=("dns_servfail", "dns_p99"))
def dns_errors(snap: Snapshot):
    """A high SERVFAIL rate or slow answers in CoreDNS's own metrics (needs Prometheus). A ratio or a percentile over a
    handful of queries means little, so with the traffic known (``dns_qps``) a quiet cluster is left alone and an
    outage is only called one over real traffic; without it the wording is soft and the severity stops at at_risk.
    Silent when DNS pods are down: dns_pods_down is the cause."""
    pods = _dns_pods(snap)
    troubles = [_trouble(p, snap.now) for p in pods]
    if any(t and t["down"] for t in troubles) or _loops(snap, pods):
        return
    qps = max((v for _, v in samples(snap, "dns_qps")), default=None)
    if qps is not None and qps < MIN_QPS:
        return
    fail = max((v for _, v in samples(snap, "dns_servfail")), default=None)
    p99 = max((v for _, v in samples(snap, "dns_p99")), default=None)
    bad_fail = fail is not None and fail >= 0.05
    bad_slow = p99 is not None and p99 >= 1.0
    if not (bad_fail or bad_slow):
        return
    firm = qps is not None and qps >= BUSY_QPS
    severity = "broken" if firm and ((fail or 0) >= 0.2 or (p99 or 0) >= 4.0) else "at_risk"
    evidence = []
    if bad_fail:
        evidence.append(f"SERVFAIL: {_percent(fail)} of answers over the last 5 min")
    if bad_slow:
        evidence.append(f"p99 answer time: {p99:.1f}s over the last 5 min")
    evidence.append(f"traffic: {qps:.0f} queries a second" if qps is not None else "traffic: not known")
    soft = qps is None  # without the traffic under them, the numbers only look bad
    if bad_fail and bad_slow:
        title = (
            f"Cluster DNS {'looks to be struggling' if soft else 'is struggling'}: {_percent(fail)} of answers are "
            f"SERVFAIL and the p99 is {p99:.1f}s"
        )
    elif bad_fail:
        title = (
            f"SERVFAIL looks high in cluster DNS: {_percent(fail)} of answers"
            if soft
            else f"Cluster DNS is failing lookups: {_percent(fail)} of answers are SERVFAIL"
        )
    else:
        title = (
            f"Cluster DNS looks slow: the slowest 1% of lookups take {p99:.1f}s or more"
            if soft
            else f"Cluster DNS is slow: the slowest 1% of lookups take {p99:.1f}s or more"
        )
    cause = (
        "CoreDNS answers SERVFAIL when its upstream resolvers do not answer, and slows down when it is "
        "overloaded or throttled; likely one of those"
        + (", as the DNS pods are Ready." if pods and not any(troubles) else ".")
        + (
            " No traffic figures were available, so a few failed lookups could look like a large share."
            if qps is None
            else ""
        )
    )
    yield Finding(
        "dns_errors",
        "dns",
        severity,
        "kube-system/service/kube-dns",
        title,
        cause,
        "Read the CoreDNS log for upstream timeouts, and test the upstream resolver from a node.",
        "kubectl -n kube-system logs -l k8s-app=kube-dns --tail=50",
        evidence,
        affects=len(snap.get("pods")) if severity == "broken" else 0,
        covers={_ref(p) for p in pods},
    )


@check("dns", needs=("pods",), rank=20)
def dns_forwarding_loop(snap: Snapshot):
    """CoreDNS exits because its loop plugin found the Corefile forwarding queries back to itself."""
    _need_dns(snap)
    pods = _dns_pods(snap)
    loops = _loops(snap, pods)
    if not loops:
        return
    serving = len(pods) - len(loops)
    first = next(iter(loops))
    ns = namespace(next(p for p in pods if name(p) == first))
    cm = "dns-default" if ns == "openshift-dns" else "coredns"
    yield Finding(
        "dns_forwarding_loop",
        "dns",
        "broken" if serving <= 0 else "at_risk",
        next(_owner(p) for p in pods if name(p) == first),
        "CoreDNS keeps crashing because its Corefile forwards queries back to itself (a DNS loop)",
        "CoreDNS's loop plugin detected that the queries it forwards come back to it, and stops on purpose; "
        "likely the node's /etc/resolv.conf lists a local stub resolver (127.0.0.53 with systemd-resolved) "
        "that the pod then uses as its upstream.",
        "Point `forward` in the coredns ConfigMap at the real upstream servers, or start kubelet with "
        "--resolv-conf pointing at the real resolv.conf, then restart CoreDNS.",
        f"kubectl -n {ns} get configmap {cm} -o yaml",
        _more([f"{n}: {line}" for n, line in loops.items()], 4),
        affects=len(snap.get("pods")) if serving <= 0 else 0,
        covers={_ref(p) for p in pods if name(p) in loops},
    )


@check("dns", needs=("pods", "nodes"), rank=20)
def dns_nodelocal_down(snap: Snapshot):
    """NodeLocal DNS pods that are down on nodes that are themselves fine: pods there lose their local resolver."""
    pods = [
        p
        for p in snap.get("pods")
        if namespace(p) == "kube-system"
        and _live(p)
        and (_labels(p).get("k8s-app") == "node-local-dns" or name(p).startswith("node-local-dns-"))
    ]
    if not pods:
        return
    ready_nodes = {name(n) for n in snap.get("nodes") if condition(n, "Ready").get("status") == "True"}
    down = [p for p in pods if spec(p).get("nodeName") in ready_nodes and (t := _trouble(p, snap.now)) and t["down"]]
    if not down:
        return
    names = ", ".join(sorted(spec(p).get("nodeName") for p in down)[:3]) + ("…" if len(down) > 3 else "")
    everywhere = len(down) == len(pods)
    yield Finding(
        "dns_nodelocal_down",
        "dns",
        "broken" if everywhere else "at_risk",
        _owner(down[0]),
        f"NodeLocal DNS is down on {len(down)} of {len(pods)} nodes ({names}): pods there lose their local resolver",
        "Pods on these nodes send DNS to the node-local cache (169.254.20.10 or the kube-dns address); with its "
        "pod down, their lookups likely time out until it is back.",
        "Read why the node-local-dns pod fails on these nodes and fix that.",
        f"kubectl -n kube-system describe pod {name(down[0])}",
        _more([(_trouble(p, snap.now) or {}).get("line", name(p)) for p in down], 4),
        covers={_ref(p) for p in down},
    )
