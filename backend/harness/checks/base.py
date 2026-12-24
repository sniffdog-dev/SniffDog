"""The pieces every check is built from: the snapshot it reads, the finding it returns, and the runner."""

from __future__ import annotations

import importlib
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Literal

from ..casualties import ts
from ..redaction import redact_text
from ..workload import is_copy

logger = logging.getLogger(__name__)

AREAS = {"control_plane": "Control plane", "nodes": "Nodes", "dns": "Cluster DNS", "network": "Networking",
         "scheduling": "Scheduling", "storage": "Storage", "access": "Certificates and access", "rollouts": "Rollouts",
         "jobs": "Jobs and autoscaling"}
NO_METRICS = "needs Prometheus"
NOT_MEASURED = "your Prometheus has no data for it"
NO_RIGHT = "no permission"
SEVERITIES = ("broken", "at_risk", "notice")  # failing now; will fail, or fails under load; worth knowing

# What a snapshot can hold: key -> (API path, group is optional: absent on many clusters)
RESOURCES: dict[str, tuple[str, bool]] = {
    "pods": ("/api/v1/pods", False), "events": ("/api/v1/events", False), "nodes": ("/api/v1/nodes", False),
    "services": ("/api/v1/services", False), "configmaps": ("/api/v1/namespaces/kube-system/configmaps", False),
    "namespaces": ("/api/v1/namespaces", False), "persistentvolumeclaims": ("/api/v1/persistentvolumeclaims", False),
    "persistentvolumes": ("/api/v1/persistentvolumes", False), "resourcequotas": ("/api/v1/resourcequotas", False),
    "serviceaccounts": ("/api/v1/serviceaccounts", False),
    "deployments": ("/apis/apps/v1/deployments", False), "replicasets": ("/apis/apps/v1/replicasets", False),
    "statefulsets": ("/apis/apps/v1/statefulsets", False), "daemonsets": ("/apis/apps/v1/daemonsets", False),
    "jobs": ("/apis/batch/v1/jobs", False), "cronjobs": ("/apis/batch/v1/cronjobs", False),
    "endpointslices": ("/apis/discovery.k8s.io/v1/endpointslices", False),
    "ingresses": ("/apis/networking.k8s.io/v1/ingresses", False),
    "ingressclasses": ("/apis/networking.k8s.io/v1/ingressclasses", False),
    "networkpolicies": ("/apis/networking.k8s.io/v1/networkpolicies", False),
    "poddisruptionbudgets": ("/apis/policy/v1/poddisruptionbudgets", False),
    "horizontalpodautoscalers": ("/apis/autoscaling/v2/horizontalpodautoscalers", False),
    "storageclasses": ("/apis/storage.k8s.io/v1/storageclasses", False),
    "volumeattachments": ("/apis/storage.k8s.io/v1/volumeattachments", False),
    "csidrivers": ("/apis/storage.k8s.io/v1/csidrivers", False),
    "priorityclasses": ("/apis/scheduling.k8s.io/v1/priorityclasses", False),
    "validatingwebhookconfigurations":
        ("/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations", False),
    "mutatingwebhookconfigurations": ("/apis/admissionregistration.k8s.io/v1/mutatingwebhookconfigurations", False),
    "apiservices": ("/apis/apiregistration.k8s.io/v1/apiservices", False),
    "leases": ("/apis/coordination.k8s.io/v1/namespaces/kube-node-lease/leases", False),
    "certificatesigningrequests": ("/apis/certificates.k8s.io/v1/certificatesigningrequests", False),
    "certificates": ("/apis/cert-manager.io/v1/certificates", True),
    "gateways": ("/apis/gateway.networking.k8s.io/v1/gateways", True),
    "httproutes": ("/apis/gateway.networking.k8s.io/v1/httproutes", True),
    "bgppeers": ("/apis/crd.projectcalico.org/v1/bgppeers", True),
    "bgpconfigurations": ("/apis/crd.projectcalico.org/v1/bgpconfigurations", True),
    "ippools": ("/apis/crd.projectcalico.org/v1/ippools", True),
    "nodepools": ("/apis/karpenter.sh/v1/nodepools", True), "nodeclaims": ("/apis/karpenter.sh/v1/nodeclaims", True),
}
# Those that belong to no namespace, or are read in one of the system's. The others can also be read namespace by namespace.
WHOLE = {"nodes", "namespaces", "configmaps", "leases", "persistentvolumes", "ingressclasses", "storageclasses", "volumeattachments",
         "csidrivers", "priorityclasses", "validatingwebhookconfigurations", "mutatingwebhookconfigurations", "apiservices",
         "certificatesigningrequests", "bgppeers", "bgpconfigurations", "ippools", "nodepools", "nodeclaims"}


@dataclass
class Snapshot:
    """What the cluster said at one moment. Objects are API JSON (camelCase dicts); Secrets are never read."""

    objects: dict[str, list[dict]] = field(default_factory=dict)  # key of RESOURCES -> items; absent: not read
    missing: dict[str, str] = field(default_factory=dict)  # key -> why it could not be read
    only: tuple[str, ...] = ()  # an account that may not read every namespace: the ones that were read
    partial: set[str] = field(default_factory=set)  # and the keys of ``objects`` that hold only those
    metrics: dict[str, list[dict]] = field(default_factory=dict)  # METRICS name -> Prometheus vector; absent: not read
    prometheus: bool = False  # whether there is one that was asked: it may have had nothing at all
    now: float = field(default_factory=time.time)
    server_now: float | None = None  # the API server's clock; this machine's may be off. None: it did not say
    version: str = ""  # the API server's, e.g. "v1.33.2"
    health: dict[str, str] = field(default_factory=dict)  # /readyz?verbose, per check: "ok" or what it said

    memo: dict = field(default_factory=dict, repr=False, compare=False)  # work that several checks share
    _events: tuple | None = field(default=None, repr=False, compare=False)  # (the list it was made from, index)

    def events_by_name(self) -> dict[str, list[tuple[float, dict]]]:
        """Events by the name of the object they are about, with their time, newest first. Made once."""
        events = self.get("events")
        if self._events is None or self._events[0] is not events or self._events[1] != len(events):
            index: dict[str, list[tuple[float, dict]]] = {}
            for e in events:
                about = e.get("involvedObject") or e.get("regarding") or {}
                index.setdefault(about.get("name") or "", []).append((event_time(e), e))
            for rows in index.values():
                rows.sort(key=lambda r: r[0], reverse=True)
            self._events = (events, len(events), index)
        return self._events[2]

    def get(self, key: str) -> list[dict]:
        return self.objects.get(key) or []


# Prometheus instant queries a check may read from ``metrics``. Every one is optional: nothing may depend on it alone.
METRICS: dict[str, str] = {
    "node_conntrack": "max by (instance, node) (node_nf_conntrack_entries / node_nf_conntrack_entries_limit)",
    "node_memory_available": "min by (instance, node) (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
    "node_disk_available": 'min by (instance, node) (node_filesystem_avail_bytes{mountpoint="/"} / '
                           'node_filesystem_size_bytes{mountpoint="/"} '
                           'unless node_filesystem_readonly{mountpoint="/"} == 1)',
    "node_inodes_free": 'min by (instance, node) (node_filesystem_files_free{mountpoint="/"} / '
                        'node_filesystem_files{mountpoint="/"} unless node_filesystem_readonly{mountpoint="/"} == 1)',
    "volume_free": "min by (namespace, persistentvolumeclaim) "
                   "(kubelet_volume_stats_available_bytes / kubelet_volume_stats_capacity_bytes)",
    "volume_inodes_free": "min by (namespace, persistentvolumeclaim) "
                          "(kubelet_volume_stats_inodes_free / kubelet_volume_stats_inodes)",
    "dns_servfail": 'sum(rate(coredns_dns_responses_total{rcode="SERVFAIL"}[5m])) / '
                    "sum(rate(coredns_dns_responses_total[5m]))",
    "dns_qps": "sum(rate(coredns_dns_requests_total[5m]))",
    "dns_p99": "histogram_quantile(0.99, sum by (le) (rate(coredns_dns_request_duration_seconds_bucket[5m])))",
    "api_errors": 'sum(rate(apiserver_request_total{code=~"5.."}[5m])) / sum(rate(apiserver_request_total[5m]))',
    "api_p99": 'histogram_quantile(0.99, sum by (le, verb) (rate(apiserver_request_duration_seconds_bucket'
               '{verb!~"WATCH|CONNECT",subresource!~"proxy|log|exec|attach|portforward"}[5m])))',
    "etcd_fsync_p99": "histogram_quantile(0.99, sum by (le) (rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m])))",
    "etcd_db_used": "max(etcd_mvcc_db_total_size_in_bytes / etcd_server_quota_backend_bytes)",
    "storage_objects": "topk(5, max by (resource) (apiserver_storage_objects))",
    "webhook_p99": "histogram_quantile(0.99, sum by (le, name) "
                   "(rate(apiserver_admission_webhook_admission_duration_seconds_bucket[5m])))",
    "pod_memory_of_limit": 'max by (namespace, pod, container) (container_memory_working_set_bytes{container!=""}) / '
                           'max by (namespace, pod, container) (kube_pod_container_resource_limits{resource="memory"})',
    "pod_memory_working_set": 'sum by (namespace, pod) (container_memory_working_set_bytes{container!=""})',
    "pod_throttled": 'sum by (namespace, pod) (rate(container_cpu_cfs_throttled_periods_total{container!=""}[15m])) / '
                     'sum by (namespace, pod) (rate(container_cpu_cfs_periods_total{container!=""}[15m]))',
}


@dataclass
class Finding:
    check: str  # the check's name, e.g. "dns_pods_down"
    area: str  # a key of AREAS
    severity: Literal["broken", "at_risk", "notice"]
    ref: str  # what it is about: "kube-system/deployment/coredns", "node/ip-10-0-1-7"
    title: str  # one plain sentence a tired person understands: "Cluster DNS is down: both CoreDNS pods were OOMKilled"
    cause: str  # why, as far as the evidence goes; says "likely" when it is inferred
    next_step: str  # one sentence: what to do
    command: str = ""  # a read-only or clearly safe command to run next, or ""
    evidence: list[str] = field(default_factory=list)  # short facts it rests on, as the cluster said them
    since: float | None = None  # when it started, if known
    affects: int = 0  # how many other objects depend on it, if known
    namespaces: list[str] = field(default_factory=list)  # whose problem it is; empty: the whole cluster's
    # every object it explains: "shop/pod/web-1" for the pods it is about, all of them and not only the examples shown;
    # "shop/deployment/web" only where there is no pod to name (a quota, a missing ServiceAccount)
    covers: set[str] = field(default_factory=set)
    also: list[dict] = field(default_factory=list)  # what ``run`` folded into it: the findings that follow from this one
    # set only when the finding itself shows what the repair is: a change to submit as it is (the referee's
    # submission: workload and one of rollback / service), which a person still approves and which can be undone
    fix: dict | None = None

    def to_dict(self) -> dict:
        out = {**asdict(self), "covers": sorted(self.covers)}
        if self.fix is None:
            del out["fix"]
        return out


@dataclass
class Report:
    findings: list[Finding]
    checked: dict[str, int]  # area -> checks that ran
    not_checked: list[dict]  # {"check", "area", "why"} and, when something could not be read, "unread": {what: why}

    def to_dict(self) -> dict:
        return {"findings": [f.to_dict() for f in self.findings], "checked": self.checked,
                "not_checked": self.not_checked}


@dataclass(frozen=True)
class _Check:
    name: str
    area: str
    needs: tuple[str, ...]
    metrics: tuple[str, ...]
    rank: int
    fn: Callable[[Snapshot], Iterable[Finding]]


_CHECKS: dict[str, _Check] = {}


class NotChecked(Exception):
    """Raised by a check that finds it cannot judge this cluster; its text says why. Silence would pass for health."""


def check(area: str, *, needs: tuple[str, ...] = (), metrics: tuple[str, ...] = (), rank: int = 50):
    """Register a check. ``needs``: the RESOURCES keys (or "health", "version") it cannot work without. ``metrics``: for a check that lives on
    metrics alone, the METRICS it reads, of which one is enough. Without them it is "not checked", never fine. ``rank``: how close to the root cause it looks
    (10 a machine, 20 a missing or refused thing, 30 no room, 50 the rest, 70 a rollout, 80 a Service, 90 a budget): a
    finding folds into a lower-ranked one that covers everything it covers."""
    unknown = [n for n in needs if n not in RESOURCES and n not in ("health", "version")] + [m for m in metrics if m not in METRICS]
    if area not in AREAS or unknown:
        raise ValueError(f"unknown area, resource or metric: {area}, {unknown}")

    def register(fn):
        if fn.__name__ in _CHECKS and _CHECKS[fn.__name__].fn.__module__ != fn.__module__:
            raise ValueError(f"two checks are called {fn.__name__}")
        _CHECKS[fn.__name__] = _Check(fn.__name__, area, tuple(needs), tuple(metrics), rank, fn)
        return fn

    return register


def all_checks() -> dict[str, _Check]:
    for area in AREAS:  # one module each, by name: a compiled Sniffdog has no folder of files to list
        importlib.import_module(f"{__package__}.{area}")
    return _CHECKS


def _fold(found: list[Finding]) -> list[Finding]:
    """One root cause, one finding: what follows from it is listed under it. Partly explained findings stay."""
    def rank(f: Finding) -> int:
        return _CHECKS[f.check].rank if f.check in _CHECKS else 50

    kept: list[Finding] = []
    by_object: dict[str, list[Finding]] = {}  # object -> the kept findings that cover it
    for f in sorted(found, key=rank):
        explained: dict[int, list] = {}  # id of a possible cause -> [the cause, how many of these objects it explains]
        for o in f.covers:
            causes = [r for r in by_object.get(o, []) if rank(r) < rank(f)
                      and (r.severity != "notice" or f.severity == "notice")]
            if not causes:
                explained = {}
                break
            for r in causes:
                explained.setdefault(id(r), [r, 0])[1] += 1
        if explained:
            root = max(explained.values(), key=lambda e: (e[1], -rank(e[0])))[0]
            root.also.append({"check": f.check, "ref": f.ref, "title": f.title, "severity": f.severity})
            root.severity = min(root.severity, f.severity, key=SEVERITIES.index)
            continue
        kept.append(f)
        for o in f.covers:
            by_object.setdefault(o, []).append(f)
    return kept


def _unread(c: _Check, snap: Snapshot) -> dict[str, str]:
    """What a check can't do without and does not have -> why. A part does not pass for the whole: with the pods of one
    namespace nothing can be said about cluster DNS, nor about how full a node is."""
    out = {n: snap.missing.get(n, "not read") for n in c.needs
           if (not getattr(snap, n) if n in ("health", "version") else n not in snap.objects)}
    part = [n for n in c.needs if n in snap.partial]
    if part and (any(n in WHOLE for n in c.needs) or (c.area in ("control_plane", "dns") and "kube-system" not in snap.only)):
        out |= {f"{n} in other namespaces": NO_RIGHT for n in part}
    return out


def run(snap: Snapshot, only: Iterable[str] | None = None) -> Report:
    """Every check over one snapshot. A check that fails is reported as not checked and costs no other check."""
    wanted = set(only) if only is not None else None
    for kind in ("pods", "deployments", "replicasets", "events", "jobs"):  # a test copy that fails is a result, not an incident
        if kind in snap.objects:
            snap.objects[kind] = [o for o in snap.objects[kind] if not is_copy(o)]
    found: list[Finding] = []
    checked: dict[str, int] = {}
    skipped: list[dict] = []
    for c in all_checks().values():
        if wanted is not None and c.area not in wanted:
            continue
        if unread := _unread(c, snap):
            skipped.append({"check": c.name, "area": c.area, "why": "; ".join(f"{n}: {why}" for n, why in unread.items()),
                            "unread": unread})
            continue
        if c.metrics and not any(m in snap.metrics for m in c.metrics):
            skipped.append({"check": c.name, "area": c.area, "why": NOT_MEASURED if snap.metrics or snap.prometheus else NO_METRICS})
            continue
        try:
            found += list(c.fn(snap))
            checked[c.area] = checked.get(c.area, 0) + 1
        except NotChecked as exc:
            skipped.append({"check": c.name, "area": c.area, "why": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide what the others found
            logger.exception("check %s failed", c.name)
            skipped.append({"check": c.name, "area": c.area, "why": f"the check failed: {type(exc).__name__}"})
    for f in found:  # messages from the cluster are quoted, and some programs print their credentials
        f.title, f.cause = redact_text(f.title)[0], redact_text(f.cause)[0]
        f.evidence = [redact_text(e)[0] for e in f.evidence]
    found = _fold(found)
    order = list(AREAS)
    found.sort(key=lambda f: (SEVERITIES.index(f.severity), order.index(f.area), -f.affects, f.ref))
    return Report(found, checked, skipped)


# ── reading API objects ──────────────────────────────────────────────────────

def meta(o: dict) -> dict:
    return o.get("metadata") or {}


def name(o: dict) -> str:
    return meta(o).get("name") or ""


def namespace(o: dict) -> str:
    return meta(o).get("namespace") or ""


def spec(o: dict) -> dict:
    return o.get("spec") or {}


def status(o: dict) -> dict:
    return o.get("status") or {}


def condition(o: dict, kind: str) -> dict:
    """One status condition, or {}."""
    return next((c for c in status(o).get("conditions") or [] if c.get("type") == kind), {})


def selects(selector: dict | None, labels: dict | None) -> bool:
    """Whether a label selector (matchLabels and matchExpressions, or a Service's plain map) matches labels. An empty
    LabelSelector matches everything; a Service without a selector (None) matches nothing."""
    if selector is None:
        return False
    labels = labels or {}
    if "matchLabels" not in selector and "matchExpressions" not in selector:
        return all(labels.get(k) == v for k, v in selector.items())
    if any(labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
        return False
    for e in selector.get("matchExpressions") or []:
        have, values, op = labels.get(e.get("key")), e.get("values") or [], e.get("operator")
        if ((op == "In" and have not in values) or (op == "NotIn" and have in values)
                or (op == "Exists" and have is None) or (op == "DoesNotExist" and have is not None)):
            return False
    return True


def ready(pod: dict) -> bool:
    return condition(pod, "Ready").get("status") == "True" and not meta(pod).get("deletionTimestamp")


def events_about(snap: Snapshot, *, kind: str = "", name: str = "", namespace: str | None = None,
                 reasons: Iterable[str] = (), within: float = 3600) -> list[dict]:
    """Recent events on an object, newest first. They are gone after about an hour: their absence proves nothing."""
    wanted = set(reasons)
    by_name = snap.events_by_name()
    rows = by_name.get(name, []) if name else [r for rs in by_name.values() for r in rs]
    out = []
    for at, e in rows:
        about = e.get("involvedObject") or e.get("regarding") or {}
        if ((kind and about.get("kind") != kind)
                or (namespace is not None and (about.get("namespace") or "") != namespace)
                or (wanted and e.get("reason") not in wanted) or (at and at < snap.now - within)):
            continue
        out.append((at, e))
    return [e for _, e in (out if name else sorted(out, key=lambda r: r[0], reverse=True))]


def event_time(e: dict) -> float:
    series = e.get("series") or {}
    return (ts(series.get("lastObservedTime")) or ts(e.get("lastTimestamp")) or ts(e.get("eventTime"))
            or ts(meta(e).get("creationTimestamp")) or 0.0)


def samples(snap: Snapshot, metric: str) -> list[tuple[dict, float]]:
    """(labels, value) of one METRICS query; [] when there is no Prometheus or it has no such series."""
    out = []
    for r in snap.metrics.get(metric) or []:
        try:
            v = float(r["value"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if v == v and abs(v) != float("inf"):
            out.append((r.get("metric") or {}, v))
    return out
