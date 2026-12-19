"""Rollout checks: what keeps Deployments, StatefulSets and DaemonSets from being healthy, and what would stall the next
drain or upgrade. The real reason is always taken from the pods (or the ReplicaSet, when no pod could be made).

This module also holds the small helpers the storage and jobs checks share: ``pod_failure`` (why one pod is not
running), ``rollup`` (many alike findings become one) and ``cut``.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..casualties import ts
from .base import (
    SEVERITIES,
    Finding,
    Snapshot,
    check,
    condition,
    event_time,
    meta,
    name,
    namespace,
    ready,
    selects,
    spec,
    status,
)

NEW = 300.0  # seconds: anything younger is just starting, not stuck
SLOW = 600.0  # seconds a pod may take to become ready before a DaemonSet or StatefulSet is "stuck"

IMAGE = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable"}
CONFIG = {"CreateContainerConfigError", "CreateContainerError", "RunContainerError"}
ORDER = ("image", "config", "oom", "liveness", "crash", "probe", "unschedulable", "volume", "evicted")

WHY = {
    "image": "its image cannot be pulled",
    "config": "its pods cannot start because something they refer to is missing or invalid",
    "oom": "its containers are killed for running out of memory",
    "crash": "its containers keep crashing",
    "liveness": "its liveness probe keeps killing the containers",
    "probe": "its readiness probe keeps failing",
    "unschedulable": "its pods cannot be scheduled",
    "volume": "its pods cannot get their volume",
    "quota": "a resource quota stops its pods from being created",
    "denied": "the API server refuses to create its pods",
    "evicted": "the node evicted its pods",
}
STEP = {
    "image": "Check that the image and tag exist and that the cluster may pull it (registry login, imagePullSecrets), "
    "then fix the image or roll back.",
    "config": "Find the ConfigMap, Secret or key the pod names in its events and create it, or fix the reference.",
    "oom": "Raise the memory limit or find what grew; roll back if this started with the new version.",
    "crash": "Read the previous container's log for the error; roll back if this started with the new version.",
    "liveness": "Give the app time to start (a startupProbe, or a larger initialDelaySeconds) or fix the probe.",
    "probe": "Check that the app answers the readiness path and port, and what it logs when it does not.",
    "unschedulable": "Free up capacity or relax the pod's requests, selectors or tolerations until it fits.",
    "volume": "Fix the volume problem named in the pod's events (storage findings explain the common ones).",
    "quota": "Raise the namespace's quota or lower the pods' requests.",
    "denied": "Read the error on the ReplicaSet: an admission rule or quota is refusing the pods.",
    "evicted": "Look at why the node was short of resources, and give the pods realistic requests.",
}


def cut(text, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def plural(n: int, word: str, many: str = "") -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def ref(kind: str, o: dict) -> str:
    return f"{namespace(o)}/{kind.lower()}/{name(o)}"


def short(r: str) -> str:
    """ "shop/deployment/web" -> "shop/web": titles name the object the way people say it; only `ref` keeps the kind."""
    ns, _, rest = r.partition("/")
    return f"{ns}/{rest.partition('/')[2] or rest}"


def pod_ref(p: dict) -> str:
    return ref("Pod", p)


def finished(p: dict) -> bool:
    """A pod that is not coming back: Failed (such as Evicted) or Succeeded, and so no longer counts."""
    return status(p).get("phase") in ("Failed", "Succeeded")


def current(pods: list[dict]) -> list[dict]:
    """The live pods, when there are any: an old Evicted pod must not outvote what is happening now."""
    return [p for p in pods if not finished(p)] or pods


def when(o: dict, key: str = "creationTimestamp") -> float | None:
    return ts(meta(o).get(key))


def owners(o: dict) -> list[dict]:
    return meta(o).get("ownerReferences") or []


def node_ready(n: dict) -> bool:
    return condition(n, "Ready").get("status") == "True"


def unready_since(snap: Snapshot, pod: dict) -> float:
    c = condition(pod, "Ready")
    return (ts(c.get("lastTransitionTime")) if c.get("status") != "True" else None) or when(pod) or snap.now


def rollup(hits: list[tuple[str, str, Finding]], noun: str, limit: int = 3) -> list[Finding]:
    """(group key, what the group has in common, finding) -> findings; more than ``limit`` alike become one."""
    groups: dict[str, list[tuple[str, Finding]]] = defaultdict(list)
    for key, phrase, f in hits:
        groups[key].append((phrase, f))
    out: list[Finding] = []
    for items in groups.values():
        fs = [f for _, f in items]
        if len(fs) <= limit:
            out += fs
            continue
        first = fs[0]
        since = [f.since for f in fs if f.since]
        out.append(
            Finding(
                check=first.check,
                area=first.area,
                severity=min((f.severity for f in fs), key=SEVERITIES.index),
                ref=first.ref,
                title=f"{len(fs)} {noun} {items[0][0]}",
                cause=first.cause,
                next_step=first.next_step,
                command=first.command,
                evidence=[f"{f.ref}: {f.evidence[0] if f.evidence else f.title}"[:200] for f in fs[:5]],
                since=min(since) if since else None,
                affects=sum(f.affects for f in fs),
                namespaces=sorted({n for f in fs for n in f.namespaces}),
                covers={c for f in fs for c in f.covers},
            )
        )
    return out


class Ix:
    """The snapshot, indexed once per check: pods by owner, ReplicaSets by Deployment, nodes, and pod events."""

    def __init__(self, snap: Snapshot):
        self.snap = snap
        self.by_owner: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
        for p in snap.get("pods"):
            for o in owners(p):
                self.by_owner[(namespace(p), o.get("kind") or "", o.get("name") or "")].append(p)
        self.rs_by_name = {(namespace(x), name(x)): x for x in snap.get("replicasets")}
        self.rs_of: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for x in snap.get("replicasets"):
            for o in owners(x):
                if o.get("kind") == "Deployment":
                    self.rs_of[(namespace(x), o.get("name") or "")].append(x)
        self.nodes = {name(n): n for n in snap.get("nodes")}
        self.nodes_read = "nodes" in snap.objects and bool(self.nodes)
        self.pods_in: dict[str, list[dict]] = defaultdict(list)
        for p in snap.get("pods"):
            self.pods_in[namespace(p)].append(p)
        self._events: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for e in snap.get("events"):
            about = e.get("involvedObject") or e.get("regarding") or {}
            if about.get("kind") == "Pod" and event_time(e) >= snap.now - 3600:
                self._events[(about.get("namespace") or "", about.get("name") or "")].append(e)
        for lst in self._events.values():
            lst.sort(key=event_time, reverse=True)

    def events(self, pod: dict, *reasons: str) -> list[dict]:
        return [
            e for e in self._events.get((namespace(pod), name(pod)), []) if not reasons or e.get("reason") in reasons
        ]

    def liveness_kills(self, pod: dict) -> bool:
        return any(
            ("Liveness probe failed" in (e.get("message") or ""))
            or (e.get("reason") == "Killing" and "liveness probe" in (e.get("message") or ""))
            for e in self.events(pod, "Unhealthy", "Killing")
        )

    def top_owner(self, pod: dict) -> tuple[str, str]:
        """The workload a pod belongs to: Deployment (through its ReplicaSet), StatefulSet, DaemonSet, Job..."""
        own = next((o for o in owners(pod) if o.get("controller")), None) or next(iter(owners(pod)), None)
        if not own:
            return "Pod", name(pod)
        if own.get("kind") == "ReplicaSet":
            x = self.rs_by_name.get((namespace(pod), own.get("name")))
            dep = next((o for o in owners(x or {}) if o.get("kind") == "Deployment"), None)
            if dep:
                return "Deployment", dep.get("name") or ""
        return own.get("kind") or "Pod", own.get("name") or ""

    def new_rs(self, d: dict) -> dict | None:
        rss = self.rs_of.get((namespace(d), name(d)), [])

        def rev(x: dict) -> int:
            try:
                return int((meta(x).get("annotations") or {}).get("deployment.kubernetes.io/revision") or 0)
            except ValueError:
                return 0

        want = (meta(d).get("annotations") or {}).get("deployment.kubernetes.io/revision")
        return (next((x for x in rss if str(rev(x)) == str(want)), None) if want else None) or max(
            rss, key=rev, default=None
        )

    def cordoned(self, node_name: str) -> bool:
        return bool(spec(self.nodes.get(node_name) or {}).get("unschedulable"))

    def pod_node(self, pod: dict) -> str:
        n = spec(pod).get("nodeName")
        if n:
            return n
        terms = (
            ((spec(pod).get("affinity") or {}).get("nodeAffinity") or {}).get(
                "requiredDuringSchedulingIgnoredDuringExecution"
            )
            or {}
        ).get("nodeSelectorTerms") or []
        for t in terms:
            for f in t.get("matchFields") or []:
                if f.get("key") == "metadata.name" and f.get("values"):
                    return f["values"][0]
        return ""


def pod_failure(ix: Ix, pod: dict) -> tuple[str, str] | None:
    """(kind, detail) for why one pod is not working, or None if it is fine, finished or terminating. Kinds are the
    keys of WHY, minus quota and denied (those come from a ReplicaSet)."""
    st = status(pod)
    if meta(pod).get("deletionTimestamp") or st.get("phase") == "Succeeded":
        return None
    if st.get("phase") == "Failed":
        if st.get("reason") == "Evicted":
            return "evicted", cut(f"Evicted: {st.get('message')}")
        return None
    containers = {
        c.get("name"): c for c in (spec(pod).get("containers") or []) + (spec(pod).get("initContainers") or [])
    }
    live = ix.liveness_kills(pod)
    found: list[tuple[str, str]] = []
    statuses = [(cs, True) for cs in st.get("initContainerStatuses") or []] + [
        (cs, False) for cs in st.get("containerStatuses") or []
    ]
    for cs, init in statuses:
        cn, s = cs.get("name") or "", cs.get("state") or {}
        w, t = s.get("waiting") or {}, s.get("terminated") or {}
        lt = (cs.get("lastState") or {}).get("terminated") or {}
        reason = w.get("reason") or ""
        if reason in IMAGE:
            found.append(("image", cut(f"{cn}: {reason}: {w.get('message')}")))
        elif reason in CONFIG:
            found.append(("config", cut(f"{cn}: {reason}: {w.get('message')}")))
        elif t.get("reason") == "OOMKilled" or (lt.get("reason") == "OOMKilled" and not s.get("running")):
            found.append(
                (
                    "oom",
                    f"{cn}: OOMKilled (exit {(t or lt).get('exitCode')}), restarted {cs.get('restartCount') or 0} "
                    f"times",
                )
            )
        elif (
            reason == "CrashLoopBackOff"
            or (t.get("exitCode") not in (0, None))
            or (lt and (cs.get("restartCount") or 0) >= 2 and not s.get("running") and not cs.get("ready"))
        ):
            last = t or lt
            what = last.get("reason") or "exited"
            found.append(
                (
                    "liveness" if live else "crash",
                    f"{cn}: {what} with exit code {last.get('exitCode')}, restarted {cs.get('restartCount') or 0} "
                    f"times",
                )
            )
        elif (
            not init
            and st.get("phase") == "Running"
            and s.get("running")
            and cs.get("ready") is False
            and ((containers.get(cn) or {}).get("readinessProbe") or (containers.get(cn) or {}).get("startupProbe"))
        ):
            msg = next((e.get("message") for e in ix.events(pod, "Unhealthy")), "")
            found.append(("probe", cut(f"{cn}: {msg or 'readiness probe not passing'}")))
    if not found:
        sched = condition(pod, "PodScheduled")
        if sched.get("status") == "False" and sched.get("reason") == "Unschedulable":
            found.append(("unschedulable", cut(sched.get("message"))))
        elif st.get("phase") == "Pending" and any(
            ((cs.get("state") or {}).get("waiting") or {}).get("reason") in ("ContainerCreating", "PodInitializing")
            for cs, _ in statuses
        ):
            for e in ix.events(pod, "FailedMount", "FailedAttachVolume", "FailedMapVolume"):
                msg = e.get("message") or ""
                kind = "config" if re.search(r'(configmap|secret) "[^"]+" not found', msg) else "volume"
                found.append((kind, cut(msg)))
                break
    if not found:
        return None
    return min(found, key=lambda f: ORDER.index(f[0]))


def dominant(causes: list[tuple[str, str, str]]) -> tuple[str, list[str], str]:
    """(kind, details, an example pod) for [(kind, detail, pod name)]: the commonest kind, ties by ORDER."""
    count = Counter(k for k, _, _ in causes)
    kind = min(count, key=lambda k: (-count[k], ORDER.index(k) if k in ORDER else 99))
    mine = [(d, p) for k, d, p in causes if k == kind]
    return kind, [f"{p}: {d}" if not d.startswith(p) else d for d, p in mine], mine[0][1]


def step_for(kind: str | None, ns: str, pod: str = "", workload: str = "") -> tuple[str, str]:
    """(next step, read-only command) for a cause kind."""
    step = STEP.get(kind or "", "Read the pods' events to see why they are not ready.")
    if kind in ("crash", "oom", "liveness") and pod:
        return step, f"kubectl -n {ns} logs {pod} --previous"
    if kind == "quota":
        return step, f"kubectl -n {ns} describe resourcequota"
    if kind == "denied" and workload:
        return step, f"kubectl -n {ns} describe replicaset {workload}"
    if pod:
        return step, f"kubectl -n {ns} describe pod {pod}"
    return step, f"kubectl -n {ns} get pods"


def _why_rs(ix: Ix, rs: dict | None) -> tuple[str | None, list[str], str, list[dict], list[dict]]:
    """(kind, details, example pod, the failing pods, pods) for one ReplicaSet's pods, else its ReplicaFailure."""
    if not rs:
        return None, [], "", [], []
    pods = current(
        [
            p
            for p in ix.by_owner.get((namespace(rs), "ReplicaSet", name(rs)), [])
            if not meta(p).get("deletionTimestamp")
        ]
    )
    causes = [(f[0], f[1], name(p), p) for p in pods if (f := pod_failure(ix, p))]
    if causes:
        kind, details, example = dominant([c[:3] for c in causes])
        return kind, details, example, [c[3] for c in causes], pods
    failure = condition(rs, "ReplicaFailure")
    if failure.get("status") == "True":
        msg = failure.get("message") or ""
        return ("quota" if "exceeded quota" in msg.lower() else "denied"), [cut(msg)], "", [], pods
    return None, [], "", [], pods


def _covers(d: dict, failing: list[dict], pods: list[dict]) -> set[str]:
    """What a workload finding explains: its failing pods, else its pods, or the workload itself where no pod could be
    made (a quota or an admission rule)."""
    return {pod_ref(p) for p in failing or pods} or {ref("Deployment", d)}


# ── Deployments ──────────────────────────────────────────────────────────────


def _stuck_hits(ix: Ix) -> list[tuple[str, str, Finding]]:
    hits = []
    for d in ix.snap.get("deployments"):
        sp, st = spec(d), status(d)
        prog = condition(d, "Progressing")
        if prog.get("reason") != "ProgressDeadlineExceeded" or prog.get("status") == "True" or sp.get("paused"):
            continue
        want = 1 if sp.get("replicas") is None else sp["replicas"]
        gen, seen = meta(d).get("generation"), st.get("observedGeneration")
        if not want or (gen and seen and seen < gen):
            continue
        rs = ix.new_rs(d)
        kind, details, example, failing, rs_pods = _why_rs(ix, rs)
        avail = st.get("availableReplicas") or 0
        # the previous version serves only if an older ReplicaSet has ready pods: a first rollout has none
        old = [x for x in ix.rs_of.get((namespace(d), name(d)), []) if x is not rs]
        old_serving = sum((status(x).get("availableReplicas") or status(x).get("readyReplicas") or 0) for x in old)
        why = WHY.get(kind or "", "its new pods do not become ready")
        r = ref("Deployment", d)
        if old_serving:
            title = f"Deployment {short(r)} cannot finish its rollout ({why}); the old version still serves"
        elif avail:
            title = f"Deployment {short(r)} cannot finish its rollout: {avail} of {want} replicas work ({why})"
        else:
            title = f"Deployment {short(r)} has no working replica: its new version is stuck ({why})"
        step, cmd = step_for(kind, namespace(d), example, name(rs or {}))
        if old_serving:
            step += (
                f" The old version keeps serving meanwhile; `kubectl -n {namespace(d)} rollout undo "
                f"deployment/{name(d)}` puts it back."
            )
        ev = (
            [cut(prog.get("message"))]
            + (
                [
                    f"new ReplicaSet {name(rs)}: {(status(rs).get('readyReplicas') or 0)} of "
                    f"{spec(rs).get('replicas') or 0} ready"
                ]
                if rs
                else []
            )
            + details[:3]
        )
        cause = (
            f"The new version's pods are failing: {why}."
            if kind
            else "The new ReplicaSet's pods did not become ready in time and show no clearer reason."
        )
        if old_serving:
            cause += f" {old_serving} replicas of the previous version are still serving."
        elif avail:
            cause += f" {avail} of {want} replicas are working."
        # the previous version is serving right now and the new one is what fails: going back is the repair
        fix = ({"workload": {"namespace": namespace(d), "deployment": name(d)}, "rollback": {}}
               if old_serving and kind in ("image", "config", "crash", "oom", "liveness", "probe") else None)
        hits.append(
            (
                kind or "?",
                f"are stuck rolling out: {why}",
                Finding(
                    "deployment_rollout_stuck",
                    "rollouts",
                    "at_risk" if avail else "broken",
                    r,
                    title,
                    cause,
                    step,
                    cmd,
                    ev[:5],
                    ts(prog.get("lastTransitionTime")) or ts(prog.get("lastUpdateTime")),
                    affects=want,
                    namespaces=[namespace(d)],
                    covers=_covers(d, failing, rs_pods),
                    fix=fix,
                ),
            )
        )
    return hits


@check("rollouts", needs=("deployments", "replicasets", "pods"), rank=70)
def deployment_rollout_stuck(snap: Snapshot):
    """A Deployment past its progress deadline, with the real reason from the new ReplicaSet's pods."""
    return rollup(_stuck_hits(Ix(snap)), "Deployments")


def _zero_hits(ix: Ix, covered: set[str]) -> list[tuple[str, str, Finding]]:
    snap, hits = ix.snap, []
    for d in snap.get("deployments"):
        sp, st = spec(d), status(d)
        want = 1 if sp.get("replicas") is None else sp["replicas"]
        r = ref("Deployment", d)
        avail = condition(d, "Available")
        if (
            not want
            or r in covered
            or avail.get("status") == "True"
            or (st.get("readyReplicas") or 0)
            or (st.get("availableReplicas") or 0)
        ):
            continue
        since = ts(avail.get("lastTransitionTime")) or when(d) or snap.now
        if snap.now - since < NEW or snap.now - (when(d) or since) < NEW:
            continue
        pods = current(
            [
                p
                for rs in ix.rs_of.get((namespace(d), name(d)), [])
                for p in ix.by_owner.get((namespace(d), "ReplicaSet", name(rs)), [])
            ]
        )
        hits.append(_zero_finding(ix, "Deployment", d, want, pods, since))
    for s in snap.get("statefulsets"):
        want = 1 if spec(s).get("replicas") is None else spec(s)["replicas"]
        r = ref("StatefulSet", s)
        pods = current(ix.by_owner.get((namespace(s), "StatefulSet", name(s)), []))
        if not want or r in covered or (status(s).get("readyReplicas") or 0):
            continue
        since = max((unready_since(snap, p) for p in pods), default=when(s) or snap.now)
        if snap.now - since < NEW or snap.now - (when(s) or since) < NEW:
            continue
        hits.append(_zero_finding(ix, "StatefulSet", s, want, pods, since))
    return hits


def _zero_finding(ix: Ix, kind: str, o: dict, want: int, pods: list[dict], since: float):
    causes = [(f[0], f[1], name(p)) for p in pods if (f := pod_failure(ix, p))]
    failing = [p for p in pods if pod_failure(ix, p)]
    why_kind, details, example = dominant(causes) if causes else (None, [], "")
    if not causes and kind == "Deployment":  # no pod at all: the ReplicaSet may say why
        for rs in ix.rs_of.get((namespace(o), name(o)), []):
            k, d, _, _, _ = _why_rs(ix, rs)
            if k:
                why_kind, details = k, d
                break
    why = WHY.get(why_kind or "", "no replica is ready and the pods show no clear reason")
    step, cmd = step_for(why_kind, namespace(o), example)
    r = ref(kind, o)
    return (
        why_kind or "?",
        f"have no ready replica: {why}",
        Finding(
            "workload_no_available_replicas",
            "rollouts",
            "broken",
            r,
            f"{kind} {short(r)} has no working replica: 0 of {want} are ready ({why})",
            f"Nothing is serving and the {kind} wants {want}: {why}."
            if why_kind
            else f"Nothing is serving and the {kind} wants {want}, but its pods show no clearer reason.",
            step,
            cmd,
            ([f"{(status(o).get('readyReplicas') or 0)} ready of {want} wanted"] + details)[:5],
            since,
            affects=want,
            namespaces=[namespace(o)],
            covers={pod_ref(p) for p in failing or pods} or {r},
        ),
    )


def _sts_hits(ix: Ix) -> list[tuple[str, str, Finding]]:
    snap, hits = ix.snap, []
    for s in snap.get("statefulsets"):
        sp, st = spec(s), status(s)
        want = 1 if sp.get("replicas") is None else sp["replicas"]
        pods = current(ix.by_owner.get((namespace(s), "StatefulSet", name(s)), []))
        if not want or not pods or (sp.get("updateStrategy") or {}).get("type") == "OnDelete":
            continue

        def ordinal(p: dict) -> int:
            m = re.search(r"-(\d+)$", name(p))
            return int(m.group(1)) if m else -1

        pods = sorted(pods, key=ordinal, reverse=True)
        upd, cur = st.get("updateRevision"), st.get("currentRevision")
        bad = None
        stuck = [p for p in pods if not ready(p) and snap.now - unready_since(snap, p) >= SLOW and pod_failure(ix, p)]
        if upd and cur and upd != cur:
            bad = next((p for p in stuck if (meta(p).get("labels") or {}).get("controller-revision-hash") == upd), None)
            below = [name(p) for p in pods if ordinal(p) < ordinal(bad)] if bad else []
            how = f"is stuck updating on pod {name(bad)}" if bad else ""
            tail = f", so {', '.join(below)} stay on the old version" if below else ""
        if not bad and sp.get("podManagementPolicy") != "Parallel" and len(pods) < want and stuck:
            bad = min(stuck, key=ordinal)
            missing = [f"{name(s)}-{i}" for i in range(want) if f"{name(s)}-{i}" not in {name(p) for p in pods}]
            how = f"is stuck on pod {name(bad)}"
            tail = f", so {' and '.join(missing[:3])} {'are' if len(missing) > 1 else 'is'} not created"
        if not bad:
            continue
        kind, detail = pod_failure(ix, bad)
        r = ref("StatefulSet", s)
        step, cmd = step_for(kind, namespace(s), name(bad))
        none_ready = not (st.get("readyReplicas") or 0)
        hits.append(
            (
                kind,
                f"are stuck on one pod: {WHY[kind]}",
                Finding(
                    "statefulset_stuck",
                    "rollouts",
                    "broken" if none_ready else "at_risk",
                    r,
                    f"StatefulSet {short(r)} {how} ({WHY[kind]}){tail}",
                    f"A StatefulSet moves one ordinal at a time and waits for each pod to become ready, and "
                    f"{name(bad)} "
                    f"({WHY[kind]}) is not.",
                    step,
                    cmd,
                    [f"{name(bad)}: {detail}", f"{st.get('readyReplicas') or 0} of {want} ready"],
                    unready_since(snap, bad),
                    affects=want,
                    namespaces=[namespace(s)],
                    covers={pod_ref(bad)},
                ),
            )
        )
    return hits


@check("rollouts", needs=("deployments", "replicasets", "pods"), rank=70)
def workload_no_available_replicas(snap: Snapshot):
    """Deployments and StatefulSets that want replicas and have none ready, for a while, and why."""
    ix = Ix(snap)
    covered = {f.ref for _, _, f in _stuck_hits(ix)} | {f.ref for _, _, f in _sts_hits(ix)}
    return rollup(_zero_hits(ix, covered), "workloads")


@check("rollouts", needs=("statefulsets", "pods"), rank=70)
def statefulset_stuck(snap: Snapshot):
    """A StatefulSet held on one ordinal: an update that cannot move on, or a first pod that blocks the rest."""
    return rollup(_sts_hits(Ix(snap)), "StatefulSets")


@check("rollouts", needs=("daemonsets", "pods"), rank=70)
def daemonset_unavailable(snap: Snapshot):
    """DaemonSet pods that have been unhealthy for a while on nodes that are themselves fine."""
    ix, hits = Ix(snap), []
    for d in snap.get("daemonsets"):
        st = status(d)
        desired = st.get("desiredNumberScheduled") or 0
        if not desired or snap.now - (when(d) or snap.now) < SLOW:
            continue
        bad, dead = [], []
        for p in current(ix.by_owner.get((namespace(d), "DaemonSet", name(d)), [])):
            if ready(p) or meta(p).get("deletionTimestamp") or snap.now - unready_since(snap, p) < SLOW:
                continue
            n = ix.nodes.get(ix.pod_node(p))
            if n is not None and not node_ready(n):
                dead.append(ix.pod_node(p))
            elif f := pod_failure(ix, p):
                bad.append((f[0], f[1], name(p), ix.pod_node(p), p))
        if not bad:
            continue
        kind, details, example = dominant([(k, dt, p) for k, dt, p, _, _ in bad])
        nodes = sorted({n for _, _, _, n, _ in bad if n})
        r = ref("DaemonSet", d)
        step, cmd = step_for(kind, namespace(d), example)
        avail = st.get("numberAvailable") or 0
        extra = f" ({plural(len(set(dead)), 'node')} that are not Ready are left out)" if dead else ""
        hits.append(
            (
                kind,
                f"are not running on some nodes: {WHY[kind]}",
                Finding(
                    "daemonset_unavailable",
                    "rollouts",
                    "broken" if not avail else "at_risk",
                    r,
                    f"DaemonSet {short(r)} is not running on {len(bad)} of {desired} nodes ({WHY[kind]})",
                    f"On {', '.join(nodes[:5]) or 'those nodes'} the pods are unhealthy ({WHY[kind]}).{extra}",
                    step,
                    cmd,
                    details[:5],
                    min(unready_since(snap, b[4]) for b in bad),
                    affects=len(bad),
                    namespaces=[namespace(d)],
                    covers={pod_ref(b[4]) for b in bad},
                ),
            )
        )
    return rollup(hits, "DaemonSets")


# ── disruption budgets and terminating pods ──────────────────────────────────


@check("rollouts", needs=("poddisruptionbudgets", "pods"), rank=90)
def pdb_blocks_disruption(snap: Snapshot):
    """Budgets that allow no disruption, so a drain or upgrade stalls on their pods: by design, or right now."""
    ix = Ix(snap)
    design: list[tuple[str, str, Finding]] = []
    now: list[tuple[str, str, Finding]] = []
    for b in snap.get("poddisruptionbudgets"):
        st, sp = status(b), spec(b)
        expected = st.get("expectedPods") or 0
        if "disruptionsAllowed" not in st or st["disruptionsAllowed"] or not expected:
            continue
        r, ns = ref("PodDisruptionBudget", b), namespace(b)
        mine = [
            p
            for p in ix.pods_in.get(ns, [])
            if not finished(p)
            and not meta(p).get("deletionTimestamp")
            and selects(sp.get("selector"), meta(p).get("labels"))
        ]
        cordoned = Counter(ix.pod_node(p) for p in mine if ix.cordoned(ix.pod_node(p)))
        held = [f"node {n} is cordoned and runs {plural(c, 'of its pods', 'of its pods')}" for n, c in cordoned.items()]
        mu, ma = sp.get("maxUnavailable"), sp.get("minAvailable")
        by_design = (
            str(mu) in ("0", "0%")
            if mu is not None
            else (ma is not None and (str(ma) == "100%" or (isinstance(ma, int) and ma >= expected)))
        )
        if by_design:
            rule = (
                f"maxUnavailable is {mu}" if mu is not None else f"minAvailable is {ma} and it matches {expected} pods"
            )
            design.append(
                (
                    "design",
                    "allow no disruption by design, so draining or upgrading a node will stall on them",
                    Finding(
                        "pdb_blocks_disruption",
                        "rollouts",
                        "at_risk",
                        r,
                        f"PodDisruptionBudget {short(r)} allows no disruption, so draining or upgrading a node will "
                        "stall on "
                        f"its "
                        f"{expected} pods",
                        f"{rule}, so not one pod may ever be evicted voluntarily.",
                        "Allow at least one pod to be disrupted (maxUnavailable 1, or a minAvailable below the replica "
                        "count) "
                        "or run more replicas.",
                        f"kubectl -n {ns} get poddisruptionbudget {name(b)} -o yaml",
                        [f"{rule}", f"disruptionsAllowed 0 of {expected} pods"] + held,
                        affects=expected,
                        namespaces=[ns],
                    ),
                )
            )
            continue
        sick = [p for p in mine if not ready(p)]
        if not sick:
            continue
        now.append(
            (
                "now",
                "allow no disruption right now because their pods are unhealthy",
                Finding(
                    "pdb_blocks_disruption",
                    "rollouts",
                    "at_risk",
                    r,
                    f"PodDisruptionBudget {short(r)} allows no disruption right now: {len(sick)} of its "
                    f"{expected} pods are "
                    f"not healthy",
                    "The budget counts only healthy pods, and too few are healthy, so evictions (drains, upgrades) "
                    "are refused "
                    "until they recover.",
                    "Fix the unhealthy pods first; the drain continues by itself afterwards.",
                    f"kubectl -n {ns} get pods -l "
                    + ",".join(f"{k}={v}" for k, v in ((sp.get("selector") or {}).get("matchLabels") or {}).items()),
                    [f"{name(p)} is not ready" + (f" on {ix.pod_node(p)}" if ix.pod_node(p) else "") for p in sick[:3]]
                    + held,
                    affects=expected,
                    namespaces=[ns],
                    covers={pod_ref(p) for p in sick},
                ),
            )
        )
    return rollup(design, "PodDisruptionBudgets", limit=1) + rollup(now, "PodDisruptionBudgets", limit=1)


@check("rollouts", needs=("pods",), rank=90)
def pods_stuck_terminating(snap: Snapshot):
    """Pods still there well after their grace period ended: a dead node, a finalizer or a kubelet that is stuck."""
    ix = Ix(snap)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        deadline = ts(meta(p).get("deletionTimestamp"))
        if not deadline or snap.now - deadline < NEW:
            continue
        n = ix.nodes.get(spec(p).get("nodeName") or "")
        if ix.nodes_read and spec(p).get("nodeName") and (n is None or not node_ready(n)):
            groups[("node", spec(p).get("nodeName"), n is None)].append(p)
        elif meta(p).get("finalizers"):
            groups[("finalizer", ", ".join(sorted(meta(p)["finalizers"])))].append(p)
        else:
            groups[("kubelet", spec(p).get("nodeName") or "")].append(p)
    out = []
    for key, pods in groups.items():
        late = max(snap.now - ts(meta(p).get("deletionTimestamp")) for p in pods) // 60
        sts = any(o.get("kind") == "StatefulSet" for p in pods for o in owners(p))
        names = [f"{namespace(p)}/{name(p)}" for p in pods]
        if key[0] == "node":
            where = f"on node {key[1]}, which {'no longer exists' if key[2] else 'is not Ready'}"
            cause = (
                f"Node {key[1]} {'is gone from the API' if key[2] else 'is not Ready'}, so no kubelet can confirm the "
                "pods have stopped; Kubernetes keeps them until the node returns or they are force-deleted."
            )
            step = (
                "First confirm the machine is powered off or deleted (cloud console or hypervisor): if it is still "
                "running it may still be writing to its volumes. Then delete the Node object, or add the taint "
                "node.kubernetes.io/out-of-service=nodeshutdown:NoExecute, so its pods and volumes are released."
            )
        elif key[0] == "finalizer":
            where = "held by a finalizer"
            cause = (
                f"A finalizer ({key[1]}) is still on the pod, so the API server will not remove it until the "
                "controller that owns the finalizer finishes its clean-up."
            )
            step = (
                "Find why the controller that owns the finalizer is not finishing; remove it by hand only if that "
                "controller is gone."
            )
        else:
            if ix.nodes_read:
                where = f"on node {key[1]}" if key[1] else "while their node is Ready"
                cause = (
                    "The node is Ready, so the kubelet or the container runtime is likely stuck stopping a container "
                    "or unmounting a volume."
                )
            else:
                where = f"on node {key[1]}" if key[1] else "on a node whose state is unknown"
                cause = (
                    "The node's state is unknown (the node list could not be read), so it is unclear whether the node "
                    "is down or its kubelet or container runtime is stuck stopping a container or unmounting a volume."
                )
            step = "Look at the kubelet log on the node and the pod's events for the container or volume it waits on."
        out.append(
            Finding(
                "pods_stuck_terminating",
                "rollouts",
                "broken" if sts else "at_risk",
                names[0],
                f"{plural(len(pods), 'pod')} {'are' if len(pods) > 1 else 'is'} stuck Terminating {where}",
                cause + (" A StatefulSet cannot start the replacement until the old pod is gone." if sts else ""),
                step,
                f"kubectl -n {namespace(pods[0])} get pod {name(pods[0])} -o yaml",
                [
                    f"{n}: past its grace period by {int((snap.now - ts(meta(p).get('deletionTimestamp'))) // 60)} min"
                    for n, p in zip(names[:4], pods[:4])
                ]
                + ([f"longest overdue: {int(late)} min"] if len(pods) > 4 else []),
                ts(meta(pods[0]).get("deletionTimestamp")),
                affects=len(pods),
                namespaces=sorted({namespace(p) for p in pods}),
                covers={pod_ref(p) for p in pods},
            )
        )
    return out


@check("rollouts", needs=("pods",), rank=90)
def slow_drain_grace(snap: Snapshot):
    """Long grace periods on pods that a drain is waiting for now (or about to), which make upgrades slow."""
    ix = Ix(snap)
    slow: list[tuple[dict, int]] = []
    for p in snap.get("pods"):
        if any(o.get("kind") == "DaemonSet" for o in owners(p)) or status(p).get("phase") in ("Succeeded", "Failed"):
            continue
        grace = (
            meta(p).get("deletionGracePeriodSeconds")
            if meta(p).get("deletionTimestamp")
            else spec(p).get("terminationGracePeriodSeconds")
        )
        if grace and grace >= 300 and (ix.cordoned(ix.pod_node(p)) or meta(p).get("deletionTimestamp")):
            slow.append((p, int(grace)))
    if not slow:
        return []
    top = max(g for _, g in slow)
    nodes = sorted({ix.pod_node(p) for p, _ in slow if ix.pod_node(p)})
    return [
        Finding(
            "slow_drain_grace",
            "rollouts",
            "notice",
            f"{namespace(slow[0][0])}/pod/{name(slow[0][0])}",
            f"{plural(len(slow), 'pod')} on cordoned nodes {'have' if len(slow) > 1 else 'has'} long grace periods, "
            f"which makes "
            "the drain slow",
            f"The drain waits for each pod to stop on its own, and these may take up to {top // 60} min each "
            f"(terminationGracePeriodSeconds up to {top}).",
            "If the apps stop faster than that, lower terminationGracePeriodSeconds; if not, give the drain more time.",
            f"kubectl get pods -A --field-selector spec.nodeName={nodes[0]}" if nodes else "",
            [f"{namespace(p)}/{name(p)}: terminationGracePeriodSeconds {g}" for p, g in slow[:5]],
            affects=len(slow),
            namespaces=sorted({namespace(p) for p, _ in slow}),
            covers={pod_ref(p) for p, _ in slow},
        )
    ]


# ── probes and restarts ──────────────────────────────────────────────────────


def _covered(ix: Ix) -> set[str]:
    stuck = _stuck_hits(ix)
    sts = _sts_hits(ix)
    refs = {f.ref for _, _, f in stuck + sts}
    return refs | {f.ref for _, _, f in _zero_hits(ix, refs)}


def _liveness_story(pod: dict) -> tuple[bool, str]:
    """(it dies shortly after each start, how)."""
    for c in spec(pod).get("containers") or []:
        lp = c.get("livenessProbe")
        if not lp:
            continue
        cs = next((x for x in status(pod).get("containerStatuses") or [] if x.get("name") == c.get("name")), {})
        last = (cs.get("lastState") or {}).get("terminated") or {}
        a, b = ts(last.get("startedAt")), ts(last.get("finishedAt"))
        budget = (lp.get("initialDelaySeconds") or 0) + (lp.get("periodSeconds") or 10) * (
            lp.get("failureThreshold") or 3
        )
        if a and b and b - a <= budget + 20 and not c.get("startupProbe"):
            return True, (
                f"each run lasts about {int(b - a)} s, which is how long the liveness probe waits ({budget} s) "
                "before it kills the container; the app likely needs longer than that to start"
            )
    return False, ""


@check("rollouts", needs=("pods",), rank=70)
def probe_failures(snap: Snapshot):
    """Readiness or liveness probes that fail on some pods of a workload that is otherwise not reported."""
    ix = Ix(snap)
    covered = _covered(ix)
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        if not meta(p).get("deletionTimestamp") and not finished(p):
            kind, owner = ix.top_owner(p)
            if kind in ("Deployment", "StatefulSet", "DaemonSet"):
                groups[(namespace(p), kind, owner)].append(p)
    hits = []
    for (ns, kind, owner), pods in groups.items():
        r = f"{ns}/{kind.lower()}/{owner}"
        if r in covered:
            continue
        sick = [
            (p, f)
            for p in pods
            if (f := pod_failure(ix, p)) and f[0] in ("probe", "liveness") and snap.now - (when(p) or snap.now) >= NEW
        ]
        if not sick:
            continue
        live = [(p, f) for p, f in sick if f[0] == "liveness"]
        probe_kind = "liveness" if live else "probe"
        sick = live or sick
        details = [f"{name(p)}: {f[1]}" for p, f in sick]
        slow_start, how = _liveness_story(sick[0][0]) if live else (False, "")
        n_ready = sum(1 for p in pods if ready(p))
        if live:
            title = f"Liveness probe keeps killing {len(sick)} of {len(pods)} pods of {kind} {short(r)}"
            cause = "The kubelet restarts containers whose liveness probe fails. " + (
                how[0].upper() + how[1:] + "."
                if how
                else "The probe fails while the app is running, so it is likely too strict or the app hangs."
            )
            step = (
                "Add a startupProbe (or raise initialDelaySeconds) so the liveness probe waits until the app is up."
                if slow_start
                else STEP["liveness"]
            )
            cmd = f"kubectl -n {ns} describe pod {name(sick[0][0])}"
        else:
            title = f"Readiness probe is failing on {len(sick)} of {len(pods)} pods of {kind} {short(r)}"
            cause = "Those pods run but are taken out of the Service because their readiness probe does not pass."
            step, cmd = step_for("probe", ns, name(sick[0][0]))
        hits.append(
            (
                probe_kind,
                "have failing probes",
                Finding(
                    "probe_failures",
                    "rollouts",
                    "broken" if not n_ready else "at_risk",
                    r,
                    title,
                    cause,
                    step,
                    cmd,
                    [cut(d) for d in details[:5]],
                    unready_since(snap, sick[0][0]),
                    affects=len(sick),
                    namespaces=[ns],
                    covers={pod_ref(p) for p, _ in sick},
                ),
            )
        )
    return rollup(hits, "workloads")


@check("rollouts", needs=("deployments", "replicasets", "pods"), rank=70)
def restart_wave_after_rollout(snap: Snapshot):
    """Most replicas of one Deployment restarting, soon after a new ReplicaSet appeared: likely the release."""
    ix = Ix(snap)
    covered = _covered(ix)
    hits = []
    for d in snap.get("deployments"):
        r = ref("Deployment", d)
        rs = ix.new_rs(d)
        born = when(rs or {})
        if r in covered or not rs or not born or snap.now - born > 3 * 3600:
            continue
        pods = [
            p
            for p in ix.by_owner.get((namespace(d), "ReplicaSet", name(rs)), [])
            if not meta(p).get("deletionTimestamp") and not finished(p)
        ]
        hot = []
        for p in pods:
            for cs in status(p).get("containerStatuses") or []:
                last = (cs.get("lastState") or {}).get("terminated") or {}
                end = ts(last.get("finishedAt"))
                if (cs.get("restartCount") or 0) >= 2 and end and end >= max(born, snap.now - 1800):
                    hot.append((p, cs, last))
                    break
        if len(hot) < 2 or len(hot) * 2 < len(pods):
            continue
        reasons = Counter(f"{lt.get('reason') or 'exit'} (exit {lt.get('exitCode')})" for _, _, lt in hot)
        old = max(
            (x for x in ix.rs_of.get((namespace(d), name(d)), []) if x is not rs),
            key=lambda x: when(x) or 0,
            default=None,
        )

        def image(x: dict | None) -> str:
            cs = ((spec(x or {}).get("template") or {}).get("spec") or {}).get("containers") or [{}]
            return cs[0].get("image") or ""

        starved = sum(lt.get("reason") == "OOMKilled" for _, _, lt in hot) * 2 > len(hot)
        ago = int((snap.now - born) // 60)
        changed = f" The image changed from {image(old)} to {image(rs)}." if old and image(old) != image(rs) else ""
        crash = sum(
            1
            for p, _, _ in hot
            if any(
                ((c.get("state") or {}).get("waiting") or {}).get("reason") == "CrashLoopBackOff"
                for c in status(p).get("containerStatuses") or []
            )
        )
        hits.append(
            (
                "wave",
                "are restarting right after a new release",
                Finding(
                    "restart_wave_after_rollout",
                    "rollouts",
                    "broken" if crash * 2 >= len(pods) else "at_risk",
                    r,
                    f"{len(hot)} of {len(pods)} pods of Deployment {short(r)} "
                    + ("run out of memory and restart" if starved else "keep restarting")
                    + (f" since the release {ago} min ago" if old else f" since this version appeared {ago} min ago"),
                    ("They were killed at their memory limit. " if starved else "")
                    + (
                        "Every replica of the new version restarts, which points to the version rather than to one pod: "
                        f"likely the release.{changed}"
                        if old
                        else f"{len(hot)} of {len(pods)} replicas do it, so it is likely how this workload is set up or built, not one bad pod."
                    ),
                    (
                        "Find what uses the memory: the previous container's log often says. Then lower that use or raise the limit"
                        if starved
                        else "Read the previous container's log"
                    )
                    + ("; if it is the release, roll back." if old else "."),
                    f"kubectl -n {namespace(d)} logs {name(hot[0][0])} --previous",
                    [
                        (
                            f"{name(p)}: restarted {cs.get('restartCount')} times, last {lt.get('reason') or 'exit'} "
                            f"(exit {lt.get('exitCode')})"
                        )
                        for p, cs, lt in hot[:3]
                    ]
                    + [", ".join(f"{k} x{v}" for k, v in reasons.items())][:1],
                    born,
                    affects=len(hot),
                    namespaces=[namespace(d)],
                    covers={pod_ref(p) for p, _, _ in hot},
                ),
            )
        )
    return rollup(hits, "Deployments")


@check("rollouts", needs=("deployments", "replicasets"))
def deployment_two_replicasets(snap: Snapshot):
    """A finished rollout that still has pods in an older ReplicaSet: usually one scaled by hand."""
    ix, hits = Ix(snap), []
    for d in snap.get("deployments"):
        prog = condition(d, "Progressing")
        if (
            prog.get("reason") != "NewReplicaSetAvailable"
            or snap.now - (ts(prog.get("lastUpdateTime")) or ts(prog.get("lastTransitionTime")) or snap.now) < 1800
            or spec(d).get("paused")
        ):
            continue
        new = ix.new_rs(d)
        old = [
            x for x in ix.rs_of.get((namespace(d), name(d)), []) if x is not new and (status(x).get("replicas") or 0)
        ]
        if not new or not old:
            continue
        r = ref("Deployment", d)
        hits.append(
            (
                "two",
                "still have an old ReplicaSet running",
                Finding(
                    "deployment_two_replicasets",
                    "rollouts",
                    "notice",
                    r,
                    (
                        f"Deployment {short(r)} finished its rollout but ReplicaSet {name(old[0])} still runs "
                        f"{status(old[0]).get('replicas')} pods"
                    ),
                    "A completed rollout scales the old ReplicaSet to zero, so someone likely scaled it up by hand or "
                    "another "
                    "controller is fighting the Deployment.",
                    "Scale the old ReplicaSet back to zero if it is not wanted.",
                    f"kubectl -n {namespace(d)} get replicaset -l "
                    + ",".join(
                        f"{k}={v}" for k, v in ((spec(d).get("selector") or {}).get("matchLabels") or {}).items()
                    ),
                    [f"{name(x)}: {status(x).get('replicas')} pods" for x in old[:3]],
                    affects=len(old),
                    namespaces=[namespace(d)],
                ),
            )
        )
    return rollup(hits, "Deployments")


# ── many things changing at once ─────────────────────────────────────────────

_SAFE = "[bcdfghjklmnpqrstvwxz2456789]"  # the alphabet Kubernetes draws generated names from: no vowels, no 0, 1, 3
_REPLICASET_POD = re.compile(rf"^(.+)-{_SAFE}{{5,10}}-{_SAFE}{{5}}$")
_STATEFULSET_POD = re.compile(r"^(.+)-\d+$")


@check("rollouts", needs=("pods", "events", "deployments", "statefulsets", "daemonsets"), rank=70)
def workloads_deleted_en_masse(snap: Snapshot):
    """Many Deployments, StatefulSets or DaemonSets whose pods were stopped in the last half hour and that no longer
    exist, in several namespaces: a mass deletion. Only the Killing events (kept about an hour) and Terminating pods
    remain as evidence; after that nothing shows it. Bare pods and Job pods (CI runners) say nothing here: only pods
    that
    a ReplicaSet or StatefulSet name could have created, or that a controller owned, count."""
    live: dict[str, dict[str, set[str]]] = {k: defaultdict(set) for k in ("Deployment", "StatefulSet", "DaemonSet")}
    total = 0
    for kind, key in (("Deployment", "deployments"), ("StatefulSet", "statefulsets"), ("DaemonSet", "daemonsets")):
        for o in snap.get(key):
            live[kind][namespace(o)].add(name(o))
            total += 1
    seen: dict[tuple[str, str, str], str] = {}
    pods_now = {(namespace(p), name(p)) for p in snap.get("pods") if not meta(p).get("deletionTimestamp")}
    ix = Ix(snap)

    def note(ns: str, kind: str, workload: str, pod: str):
        if kind in live and workload not in live[kind][ns]:
            seen.setdefault((ns, kind, workload), pod)

    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        pod, ns = about.get("name") or "", about.get("namespace") or ""
        if (
            about.get("kind") != "Pod"
            or e.get("reason") != "Killing"
            or event_time(e) < snap.now - 1800
            or (ns, pod) in pods_now
        ):
            continue
        if m := _REPLICASET_POD.match(pod):
            note(ns, "Deployment", m.group(1), pod)
        elif m := _STATEFULSET_POD.match(pod):
            note(ns, "StatefulSet", m.group(1), pod)
    stopping = []
    for p in snap.get("pods"):
        if not meta(p).get("deletionTimestamp"):
            continue
        kind, workload = ix.top_owner(p)
        if kind == "ReplicaSet" and (m := _REPLICASET_POD.match(name(p))):  # its Deployment is already gone
            kind, workload = "Deployment", m.group(1)
        if kind in live:
            stopping.append(p)
            note(namespace(p), kind, workload, name(p))
    spaces = {ns for ns, _, _ in seen}
    if len(seen) < 10 or len(spaces) < 3:
        return []
    share = len(seen) / (len(seen) + total)
    sample = [f"{ns}/{w}" for (ns, _, w) in list(seen)[:5]]
    return [
        Finding(
            "workloads_deleted_en_masse",
            "rollouts",
            "at_risk" if share >= 0.4 and len(seen) >= 20 else "notice",
            "cluster",
            f"{len(seen)} workloads in {len(spaces)} namespaces were stopped in the last 30 minutes and no longer "
            "exist",
            "Their pods were killed and no Deployment, StatefulSet or DaemonSet of that name is left, so they were "
            "deleted rather than scaled down or restarted, likely by a GitOps tool pruning or a bulk delete. There is "
            "no object left in the API to say who did it.",
            "Check your GitOps tool's sync and prune history and the latest change in Git, stop the sync, and restore "
            "what was removed from Git or a backup.",
            "kubectl get events -A --field-selector reason=Killing --sort-by=.lastTimestamp",
            [f"{len(seen)} workloads gone in {len(spaces)} namespaces; {total} workloads remain"] + sample[:4],
            affects=len(seen),
            covers={pod_ref(p) for p in stopping},
        )
    ]


@check("rollouts", needs=("pods", "namespaces"))
def pods_replaced_en_masse(snap: Snapshot):
    """A large share of an old cluster's pods created within minutes: something redeployed nearly everything."""
    spaces = [t for n in snap.get("namespaces") if (t := when(n))]
    if not spaces or snap.now - min(spaces) < 86400:
        return []
    ix = Ix(snap)
    born = [
        (t, p)
        for p in snap.get("pods")
        if not meta(p).get("deletionTimestamp")
        and not any(o.get("kind") in ("DaemonSet", "Job") for o in owners(p))
        and (t := when(p))
    ]
    recent = sorted((x for x in born if snap.now - x[0] <= 3 * 3600), key=lambda x: x[0])
    pods = born
    best_lo, best_hi, lo = 0, -1, 0
    for hi in range(len(recent)):
        while recent[hi][0] - recent[lo][0] > 300:
            lo += 1
        if hi - lo > best_hi - best_lo:
            best_lo, best_hi = lo, hi
    best = [p for _, p in recent[best_lo : best_hi + 1]]
    workloads = {(namespace(p), *ix.top_owner(p)) for p in best}
    if len(best) < 20 or len(workloads) < 8 or len({w[0] for w in workloads}) < 3 or len(best) < 0.4 * len(pods):
        return []
    return [
        Finding(
            "pods_replaced_en_masse",
            "rollouts",
            "notice",
            "cluster",
            (
                f"{len(best)} pods of {len(workloads)} workloads were created within 5 minutes, "
                f"{len(best) * 100 // len(pods)}% of the cluster"
            ),
            "Nearly every workload was replaced at once, which a normal rollout does not do: likely a global change, a "
            "mass redeploy or a restore.",
            "If you did not do this, look at what pushed it (the GitOps tool, a Helm release, a CI job).",
            "kubectl get pods -A --sort-by=.metadata.creationTimestamp",
            [f"{namespace(p)}/{name(p)}" for p in best[:4]],
            min(when(p) for p in best),
            affects=len(best),
        )
    ]
