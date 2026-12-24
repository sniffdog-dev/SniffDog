"""A small cluster that moves: the controllers of Deployments, StatefulSets and DaemonSets, the machines that run their pods
and what those pods read, all on a test's fake clock.

The rules are those of Kubernetes' own controllers (pkg/controller/{deployment,replicaset,statefulset,daemon}, v1.34), as far
as these tests need them. tests/control_plane runs the same journeys against the real ones."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import re

from backend.harness import kinds
from backend.harness.kube import as_go_writes, for_kubectl
from backend.harness.prometheus import _pods_in, parse_k8s_entity
from backend.harness.spread import Spread

from . import go_template
from .kube_fakes import ApiError, Cluster, _Apps, _Batch, _Core

REVISION = "deployment.kubernetes.io/revision"
HASH = "pod-template-hash"
ROLLS = "controller-revision-hash"


EPOCH = 1_790_000_000  # the time of day when a test's clock is at zero


def stamp(at: float) -> str:
    return dt.datetime.fromtimestamp(EPOCH + at, dt.timezone.utc).isoformat().replace("+00:00", "Z")


ALPHABET = "bcdfghjklmnpqrstvwxz2456789"  # of the names Kubernetes makes up


def _hash(template: dict) -> str:
    """A pod-template-hash: 32 bits as a decimal number, and each of its digits as one of these characters."""
    number = int(hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()[:8], 16)
    return "".join(ALPHABET[ord(digit) % len(ALPHABET)] for digit in str(number))


def _made_up(serial: int) -> str:
    return "".join(ALPHABET[int(digit)] for digit in f"{serial:05d}")


def _count(value, of: int, up: bool) -> int:
    if isinstance(value, str) and value.endswith("%"):
        part = of * int(value[:-1]) / 100
        return math.ceil(part) if up else math.floor(part)
    return int(value or 0)


def ready(pod: dict) -> bool:
    return any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"]["conditions"])


def leaving(pod: dict) -> bool:
    return bool(pod["metadata"].get("deletionTimestamp"))


class MovingCluster(Cluster):
    def __init__(self, clock, nodes=("node-0", "node-1", "node-2"), starts_in: float = 8.0, stops_in: float = 2.0) -> None:
        super().__init__()
        self.apps, self.core, self.batch = MovingApps(self), MovingCore(self), MovingBatch(self)
        self.rbac, self.policy, self.autoscaling = MovingRbac(self), MovingPolicy(self), MovingAutoscaling(self)
        self.clock, self.at = clock, clock.now()
        self.starts_in, self.stops_in = starts_in, stops_in
        self.kubelet, self.arms_come_up = True, False  # nothing runs before a machine has started it
        self.serial, self.busy = 0, False
        self.past: list[dict] = []  # pods that are gone, which the metrics still know
        self.when: dict[str, dict] = {}  # pod uid -> {"born", "ready", "gone"}
        self.why_not = lambda pod: None  # (pod) -> why this one cannot run, whatever it is told to run
        self.sizes: dict[str, int] = {}  # Deployment uid -> how many pods it had to run at the last look
        for name in nodes:
            self.add("node", {"metadata": {"name": name, "namespace": "", "labels": {"kubernetes.io/hostname": name}}})

    # ── time ─────────────────────────────────────────────────────────────

    def run_pods(self) -> None:
        self.catch_up()

    def catch_up(self) -> None:
        if self.busy:
            return
        self.busy = True
        try:
            while self.at < self.clock.now():
                self.at = min(self.at + 1.0, self.clock.now())
                self._settle()
            self._settle()
        finally:
            self.busy = False

    def _settle(self) -> None:
        for _ in range(200):
            if not (self._machines() | self._each("deployment", self._deployment) | self._each("replicaset", self._replica_set)
                    | self._each("statefulset", self._stateful_set) | self._each("daemonset", self._daemon_set)):
                return
        raise AssertionError("the controllers never came to rest")

    def _each(self, kind: str, sync) -> bool:
        return any([sync(obj, ns) for (k, ns, _), obj in list(self.objects.items()) if k == kind])

    # ── the API ──────────────────────────────────────────────────────────

    def get(self, kind, name, namespace="shop"):
        self.catch_up()
        return super().get(kind, name, namespace)

    def list(self, kind, namespace):
        self.catch_up()
        return super().list(kind, namespace)

    def patch(self, kind, name, namespace, body, dry_run=None):
        self.catch_up()
        before = copy.deepcopy(self.objects.get((kind, namespace, name)))
        new = super().patch(kind, name, namespace, body, dry_run)
        if before is not None and new.get("spec") != before.get("spec"):
            new["metadata"]["generation"] = (before["metadata"].get("generation") or 1) + 1
            if not dry_run:
                self.objects[(kind, namespace, name)]["metadata"]["generation"] = new["metadata"]["generation"]
        if not dry_run:
            self.catch_up()
        return new

    def replace(self, kind, name, namespace, body):
        """A PUT of the whole object. Its status and what the server owns stay as they are."""
        self.catch_up()
        old = self.get(kind, name, namespace)
        version = (body.get("metadata") or {}).get("resourceVersion")
        if version and version != old["metadata"]["resourceVersion"]:
            raise ApiError(409, "the object has been modified")
        new = copy.deepcopy(body)
        new["metadata"] = {**new.get("metadata", {}), "namespace": namespace,
                           **{k: old["metadata"][k] for k in ("uid", "generation", "resourceVersion")}}
        new["status"] = old.get("status")
        new["metadata"]["generation"] += new["spec"] != old["spec"]
        self.bump(new)
        self.objects[(kind, namespace, name)] = new
        self.writes.append((kind, name, copy.deepcopy(body)))
        self.catch_up()
        return copy.deepcopy(new)

    def delete(self, kind, name, namespace):
        gone = self.objects.get((kind, namespace, name))
        super().delete(kind, name, namespace)
        if gone is not None:  # what it owned goes with it
            for (k, ns, n), obj in list(self.objects.items()):
                owners = [o.get("uid") for o in obj["metadata"].get("ownerReferences") or []]
                if ns == namespace and gone["metadata"]["uid"] in owners and not any(
                        o["metadata"].get("uid") in owners for o in self.objects.values()):  # the last of them
                    self.delete(k, n, ns)
            for pod in self._owned(gone, namespace):
                self._stop(pod)

    def add(self, kind, obj):
        self.serial += 1
        obj.setdefault("metadata", {}).setdefault("uid", f"uid-{kind}-{obj['metadata']['name']}-{self.serial}")
        obj["metadata"].setdefault("generation", 1)
        return super().add(kind, obj)

    def pods_of(self, name: str, ns: str = "shop") -> dict[str, dict]:
        """The pods that run now, by name, of the workload a test means."""
        self.catch_up()
        return {p["metadata"]["name"]: p for p in self.pods if p["metadata"]["namespace"] == ns
                and re.fullmatch(kinds.pod_names(name), p["metadata"]["name"])}

    # ── machines ─────────────────────────────────────────────────────────

    def make_pod(self, ns: str, name: str, template: dict, owner: tuple[str, str, str], labels: dict, node: str) -> dict:
        self.serial += 1
        uid = f"pod-{self.serial}"
        pod = {"metadata": {"name": name, "namespace": ns, "uid": uid, "creationTimestamp": stamp(self.at),
                            "labels": {**(template["metadata"].get("labels") or {}), **labels},
                            "annotations": dict(template["metadata"].get("annotations") or {}),
                            "ownerReferences": [{"kind": owner[0], "name": owner[1], "uid": owner[2], "controller": True}]},
               "spec": {**copy.deepcopy(template["spec"]), "nodeName": node},
               "status": {"phase": "Pending", "conditions": [{"type": "Ready", "status": "False"}], "containerStatuses": [
                   {"name": c["name"], "ready": False, "restartCount": 0, "state": {"waiting": {"reason": "ContainerCreating"}}}
                   for c in template["spec"]["containers"]]}}
        self.when[uid] = {"born": self.at, "ready": self.at + self.starts_in}
        self.pods.append(pod)
        return pod

    def delete_pod(self, name: str, ns: str) -> None:
        self.catch_up()
        pod = next((p for p in self.pods if (p["metadata"]["namespace"], p["metadata"]["name"]) == (ns, name)), None)
        if pod is None:
            raise ApiError(404, f"no pod {ns}/{name}")
        self.writes.append(("pod", name, "delete"))
        self._stop(pod)
        self.catch_up()

    def _stop(self, pod: dict) -> bool:
        if leaving(pod):
            return False
        pod["metadata"]["deletionTimestamp"] = stamp(self.at + self.stops_in)
        self.when[pod["metadata"]["uid"]]["gone"] = self.at + self.stops_in
        return True

    def _machines(self) -> bool:
        moved = False
        for pod in list(self.pods):
            t, status = self.when[pod["metadata"]["uid"]], pod["status"]
            if "gone" in t:
                if self.at >= t["gone"]:
                    self.pods.remove(pod)
                    self.past.append(pod)
                    moved = True
                continue
            reason = self.why_not(pod) or self.why_broken(pod["spec"])
            if reason:
                deaths = int((self.at - t["born"]) // 20) if reason == "CrashLoopBackOff" else 0
                now = {"phase": "Running" if reason == "CrashLoopBackOff" else "Pending",
                       "conditions": [{"type": "Ready", "status": "False"}], "containerStatuses": [
                           {"name": c["name"], "ready": False, "restartCount": deaths, "state": {"waiting": {"reason": reason}},
                            **({"lastState": {"terminated": {"reason": "Error", "exitCode": 1}}} if deaths else {})}
                           for c in pod["spec"]["containers"]]}
                if self.at > t["born"] and status != now:
                    pod["status"], moved = now, True
            elif not ready(pod) and self.at >= t["ready"]:
                pod["status"] = {"phase": "Running", "conditions": [
                    {"type": "Ready", "status": "True", "lastTransitionTime": stamp(self.at)}], "containerStatuses": [
                        {"name": c["name"], "ready": True, "restartCount": 0, "state": {"running": {"startedAt": stamp(self.at)}}}
                        for c in pod["spec"]["containers"]]}
                t["ready"], moved = self.at, True
        return moved

    def _available(self, pod: dict, seconds: float) -> bool:
        return not leaving(pod) and ready(pod) and self.at - self.when[pod["metadata"]["uid"]]["ready"] >= (seconds or 0)

    def _owned(self, obj: dict, ns: str) -> list[dict]:
        return [p for p in self.pods if p["metadata"]["namespace"] == ns
                and p["metadata"]["ownerReferences"][0]["uid"] == obj["metadata"]["uid"]]

    # ── ReplicaSets and Deployments ──────────────────────────────────────

    def _replica_set(self, rs: dict, ns: str) -> bool:
        if "sync" not in rs:  # a revision a test only wrote down, for the history
            return False
        pods, want = [p for p in self._owned(rs, ns) if not leaving(p)], rs["spec"]["replicas"]
        moved = False
        for _ in range(want - len(pods)):
            self.serial += 1
            node = sorted((n for (k, _, n) in self.objects if k == "node"),
                          key=lambda n: (sum(p["spec"]["nodeName"] == n for p in self.pods), n))[0]
            self.make_pod(ns, f"{rs['metadata']['name']}-"[:58] + _made_up(self.serial), rs["spec"]["template"],
                          ("ReplicaSet", rs["metadata"]["name"], rs["metadata"]["uid"]), {}, node)
            moved = True
        # what is not ready goes first, then the youngest
        for pod in sorted(pods, key=lambda p: (ready(p), -self.when[p["metadata"]["uid"]]["ready"]))[:max(len(pods) - want, 0)]:
            moved |= self._stop(pod)
        pods = [p for p in self._owned(rs, ns) if not leaving(p)]
        status = {"replicas": len(pods), "readyReplicas": sum(map(ready, pods)),
                  "availableReplicas": sum(self._available(p, rs["spec"].get("minReadySeconds")) for p in pods)}
        moved |= rs.get("status") != status
        rs["status"] = status
        return moved

    def _deployment(self, dep: dict, ns: str) -> bool:
        spec, meta = dep["spec"], dep["metadata"]
        mine = [rs for (k, n, _), rs in self.objects.items() if k == "replicaset" and n == ns
                and any(o.get("uid") == meta["uid"] for o in rs["metadata"].get("ownerReferences") or [])]

        def number(rs):
            return int(rs["metadata"]["annotations"][REVISION])

        def plain(template):
            out = copy.deepcopy(template)
            (out["metadata"].get("labels") or {}).pop(HASH, None)
            return out

        new = next((rs for rs in mine if plain(rs["spec"]["template"]) == spec["template"]), None)
        moved, want = False, spec["replicas"]
        if new is None and not spec.get("paused"):
            tag = _hash(spec["template"])
            template = copy.deepcopy(spec["template"])
            template["metadata"].setdefault("labels", {})[HASH] = tag
            new = self.add("replicaset", {
                "metadata": {"name": f"{meta['name']}-{tag}", "namespace": ns, "annotations": {REVISION: "0"},
                             "ownerReferences": [{"kind": "Deployment", "name": meta["name"], "uid": meta["uid"],
                                                  "controller": True}]},
                "spec": {"replicas": 0, "template": template}, "sync": True})
            mine.append(new)
            moved = True
        olds = [rs for rs in mine if rs is not new]
        if new is not None:
            new["sync"] = True
            top = max((number(rs) for rs in olds), default=0)
            if number(new) <= top:
                new["metadata"]["annotations"][REVISION] = str(top + 1)
                moved = True
            meta.setdefault("annotations", {})[REVISION] = str(number(new))
        if new is not None:  # the versions before it keep the patience they were made with
            new["spec"]["minReadySeconds"] = spec.get("minReadySeconds") or 0
        for rs in mine:
            rs.setdefault("status", {"replicas": 0, "readyReplicas": 0, "availableReplicas": 0})
        scaled, self.sizes[meta["uid"]] = self.sizes.get(meta["uid"], want) != want, want
        moved |= self._scale(dep, new, olds, want) if spec.get("paused") or scaled else self._roll(dep, new, olds, want)
        alive = [rs["status"] for rs in mine]
        status = {"observedGeneration": meta.get("generation", 1), "replicas": sum(s["replicas"] for s in alive),
                  "updatedReplicas": new["status"]["replicas"] if new else 0,
                  "readyReplicas": sum(s["readyReplicas"] for s in alive),
                  "availableReplicas": sum(s["availableReplicas"] for s in alive)}
        moved |= dep.get("status") != status
        dep["status"] = status
        return moved

    @staticmethod
    def _limits(dep: dict, want: int) -> tuple[int, int]:
        strategy = dep["spec"].get("strategy") or {}
        rolling = strategy.get("rollingUpdate") or {"maxSurge": "25%", "maxUnavailable": "25%"}
        surge, gone = _count(rolling.get("maxSurge", "25%"), want, True), _count(rolling.get("maxUnavailable", "25%"), want, False)
        return (surge, gone if surge or gone else 1)

    @staticmethod
    def _to(rs: dict, n: int) -> bool:
        if rs["spec"]["replicas"] == n:
            return False
        rs["spec"]["replicas"] = n
        return True

    def _scale(self, dep: dict, new: dict | None, olds: list[dict], want: int) -> bool:
        """To its size and its surge, shared by the versions that run: when it is paused, and whenever its size has changed."""
        active = [rs for rs in [*olds, *([new] if new else [])] if rs["spec"]["replicas"] > 0]
        if len(active) <= 1:
            target = active[0] if active else new
            return self._to(target, want) if target else False
        active.sort(key=lambda rs: -rs["spec"]["replicas"])
        total, most = sum(rs["spec"]["replicas"] for rs in active), want + self._limits(dep, want)[0]
        room, added, sizes = most - total, 0, []
        for rs in active:  # in proportion, and what is left over goes to the largest
            n = rs["spec"]["replicas"]
            share = math.floor(n * most / total + 0.5) - n
            share = min(share, room - added) if room > 0 else max(share, room - added)
            sizes.append(n + share)
            added += share
        sizes[0] = max(sizes[0] + room - added, 0)
        return any([self._to(rs, size) for rs, size in zip(active, sizes)])

    def _roll(self, dep: dict, new: dict, olds: list[dict], want: int) -> bool:
        if (dep["spec"].get("strategy") or {}).get("type") == "Recreate":
            if any([self._to(rs, 0) for rs in olds]):
                return True
            return self._to(new, want) if not any(self._owned(rs, dep["metadata"]["namespace"]) for rs in olds) else False
        surge, gone = self._limits(dep, want)
        total, have = sum(rs["spec"]["replicas"] for rs in [*olds, new]), new["spec"]["replicas"]
        if have > want:
            return self._to(new, want)
        if have < want and total < want + surge:
            return self._to(new, have + min(want + surge - total, want - have))
        least = want - gone
        down = total - least - (have - new["status"]["availableReplicas"])
        if down <= 0:
            return False
        moved, left = False, down
        for rs in olds:  # what does not run goes first
            broken = min(left, rs["spec"]["replicas"] - rs["status"]["availableReplicas"])
            if broken > 0:
                moved |= self._to(rs, rs["spec"]["replicas"] - broken)
                left -= broken
        spare = sum(rs["status"]["availableReplicas"] for rs in [*olds, new]) - least
        for rs in olds:
            n = min(rs["spec"]["replicas"], max(spare, 0))
            if n:
                moved |= self._to(rs, rs["spec"]["replicas"] - n)
                spare -= n
        return moved

    # ── ControllerRevisions, StatefulSets and DaemonSets ─────────────────

    def _revision(self, obj: dict, ns: str) -> tuple[str, bool]:
        """(the name of the ControllerRevision of the current template, whether one was made or moved to the top)."""
        meta, template = obj["metadata"], obj["spec"]["template"]
        mine = [r for (k, n, _), r in self.objects.items() if k == "controllerrevision" and n == ns
                and r["metadata"]["ownerReferences"][0]["uid"] == meta["uid"]]
        top = max((r["revision"] for r in mine), default=0)
        same = next((r for r in mine if {k: v for k, v in r["data"]["spec"]["template"].items() if k != "$patch"} == template), None)
        if same is None:
            tag = _hash(template)
            self.add("controllerrevision", {
                "metadata": {"name": f"{meta['name']}-{tag}", "namespace": ns, "labels": {ROLLS: tag},
                             "ownerReferences": [{"uid": meta["uid"], "name": meta["name"], "controller": True}]},
                "revision": top + 1, "data": {"spec": {"template": {**copy.deepcopy(template), "$patch": "replace"}}}})
            return f"{meta['name']}-{tag}", True
        if same["revision"] < top:
            same["revision"] = top + 1
            return same["metadata"]["name"], True
        return same["metadata"]["name"], False

    def _template_at(self, obj: dict, ns: str, revision: str) -> dict:
        template = copy.deepcopy(self.objects[("controllerrevision", ns, revision)]["data"]["spec"]["template"])
        template.pop("$patch", None)
        return template

    def _stateful_set(self, sts: dict, ns: str) -> bool:
        spec, meta = sts["spec"], sts["metadata"]
        update, moved = self._revision(sts, ns)
        old = sts.setdefault("status", {})
        current = old.get("currentRevision") or update
        first, n = kinds.first_ordinal(sts), spec["replicas"]
        pods = {kinds.ordinal(p["metadata"]["name"]) - first: p for p in self._owned(sts, ns)}
        in_order = (spec.get("podManagementPolicy") or "OrderedReady") == "OrderedReady"
        wait = spec.get("minReadySeconds") or 0
        moved |= self._stateful_step(sts, ns, pods, n, first, in_order, wait, current, update)
        alive = [p for p in self._owned(sts, ns) if not leaving(p)]

        def at(revision):
            return sum(p["metadata"]["labels"][ROLLS] == revision for p in alive)

        status = {"observedGeneration": meta.get("generation", 1), "currentRevision": current, "updateRevision": update,
                  "replicas": len(self._owned(sts, ns)), "readyReplicas": sum(map(ready, alive)),
                  "availableReplicas": sum(self._available(p, wait) for p in alive),
                  "currentReplicas": at(current), "updatedReplicas": at(update)}
        if (spec.get("updateStrategy") or {}).get("type", "RollingUpdate") == "RollingUpdate" \
                and status["updatedReplicas"] == n == status["readyReplicas"]:
            status["currentRevision"], status["currentReplicas"] = update, n
        moved |= old != status
        sts["status"] = status
        return moved

    def _stateful_step(self, sts, ns, pods, n, first, in_order, wait, current, update) -> bool:
        kept = kinds.partition(sts)
        by_hand = kinds.replaced_by_hand(sts)
        moved = False
        for i in range(n):
            pod = pods.get(i)
            if pod is None:
                revision = current if i < kept and not by_hand else update
                name = f"{sts['metadata']['name']}-{first + i}"
                nodes = sorted(m for (k, _, m) in self.objects if k == "node")
                self.make_pod(ns, name, self._template_at(sts, ns, revision),
                              ("StatefulSet", sts["metadata"]["name"], sts["metadata"]["uid"]),
                              {ROLLS: revision, "statefulset.kubernetes.io/pod-name": name}, nodes[i % len(nodes)])
                moved = True
                if in_order:
                    return True
            elif in_order and not self._available(pod, wait):
                return moved  # it waits: for a pod to be gone, to be ready, or forever
        for i in sorted((i for i in pods if i >= n), reverse=True):
            moved |= self._stop(pods[i])
            if in_order:
                return moved
        if by_hand:
            return moved
        for i in range(n - 1, kept - 1, -1):
            pod = pods.get(i)
            if pod is None:
                return moved
            if pod["metadata"]["labels"][ROLLS] != update and not leaving(pod):
                return self._stop(pod) or moved
            if not self._available(pod, wait):
                return moved
        return moved

    def _daemon_set(self, ds: dict, ns: str) -> bool:
        spec, meta = ds["spec"], ds["metadata"]
        revision, moved = self._revision(ds, ns)
        tag = revision.removeprefix(f"{meta['name']}-")
        nodes = sorted(m for (k, _, m) in self.objects if k == "node")
        wait = spec.get("minReadySeconds") or 0
        on = {node: [p for p in self._owned(ds, ns) if p["spec"]["nodeName"] == node] for node in nodes}
        for node, there in on.items():
            if not there:
                self.serial += 1
                self.make_pod(ns, f"{meta['name']}-"[:58] + _made_up(self.serial), spec["template"], ("DaemonSet", meta["name"], meta["uid"]),
                              {ROLLS: tag}, node)
                moved = True
        strategy = spec.get("updateStrategy") or {}
        if strategy.get("type", "RollingUpdate") == "RollingUpdate":
            most = _count((strategy.get("rollingUpdate") or {}).get("maxUnavailable", 1), len(nodes), True) or 1
            out, replace, may = 0, [], []
            for node in nodes:
                live = [p for p in on[node] if not leaving(p)]
                if not live:
                    out += 1
                elif live[0]["metadata"]["labels"][ROLLS] == tag:
                    out += not self._available(live[0], wait)
                elif not self._available(live[0], wait):
                    replace.append(live[0])
                    out += 1
                else:
                    may.append(live[0])
            for pod in [*replace, *may[:max(most - out, 0)]]:
                moved |= self._stop(pod)
        alive = [p for p in self._owned(ds, ns) if not leaving(p)]
        status = {"observedGeneration": meta.get("generation", 1), "desiredNumberScheduled": len(nodes),
                  "currentNumberScheduled": len({p["spec"]["nodeName"] for p in self._owned(ds, ns)}),
                  "numberReady": sum(map(ready, alive)), "numberAvailable": sum(self._available(p, wait) for p in alive),
                  "updatedNumberScheduled": sum(p["metadata"]["labels"][ROLLS] == tag for p in alive)}
        moved |= ds.get("status") != status
        ds["status"] = status
        return moved

    # ── what a PodDisruptionBudget allows ────────────────────────────────

    @staticmethod
    def chosen(selector: dict | None, pod: dict) -> bool:
        """As metav1.LabelSelectorAsSelector does it: no selector takes nothing, an empty one takes everything."""
        if selector is None:
            return False
        labels, asks = pod["metadata"]["labels"], [*({"key": k, "operator": "In", "values": [v]} for k, v in (
            selector.get("matchLabels") or {}).items()), *(selector.get("matchExpressions") or [])]
        for ask in asks:
            value = labels.get(ask["key"])
            if not {"In": value in ask.get("values", ()), "NotIn": value not in ask.get("values", ()),
                    "Exists": value is not None, "DoesNotExist": value is None}[ask["operator"]]:
                return False
        return True

    def allowed(self, budget: dict, ns: str) -> int:
        mine = [p for p in self.pods if p["metadata"]["namespace"] == ns and self.chosen(budget["spec"]["selector"], p)]
        up, spec = sum(ready(p) and not leaving(p) for p in mine), budget["spec"]
        if "maxUnavailable" in spec:
            return max(up - (len(mine) - _count(spec["maxUnavailable"], len(mine), True)), 0)
        return max(up - _count(spec["minAvailable"], len(mine), True), 0)


# ── the clients ──────────────────────────────────────────────────────────────

class MovingApps(_Apps):
    def read_namespaced_stateful_set(self, name, ns):
        return self.c.get("statefulset", name, ns)

    def read_namespaced_daemon_set(self, name, ns):
        return self.c.get("daemonset", name, ns)

    def patch_namespaced_stateful_set(self, name, ns, body, dry_run=None):
        return self.c.patch("statefulset", name, ns, body, dry_run)

    def patch_namespaced_daemon_set(self, name, ns, body, dry_run=None):
        return self.c.patch("daemonset", name, ns, body, dry_run)

    def patch_namespaced_stateful_set_scale(self, name, ns, body, dry_run=None):
        return self.c.patch("statefulset", name, ns, body, dry_run)

    def list_namespaced_controller_revision(self, ns):
        return self.c.list("controllerrevision", ns)


class MovingCore(_Core):
    def list_namespaced_pod(self, ns, label_selector=None):
        if "sniffdog.io/undo-part=check" in (label_selector or ""):
            return {"items": copy.deepcopy(self.c.batch.trials)}
        return super().list_namespaced_pod(ns, label_selector)

    def list_node(self):
        if "node" in self.c.forbidden:
            raise ApiError(403, "cannot list nodes")
        return {"items": [copy.deepcopy(o) for (k, _, _), o in self.c.objects.items() if k == "node"]}

    def delete_namespaced_pod(self, name, ns):
        self.c.delete_pod(name, ns)

    def create_namespaced_pod_eviction(self, name, ns, body):
        self.c.catch_up()
        pod = next((p for p in self.c.pods if p["metadata"]["name"] == name), None)
        if pod is None:
            raise ApiError(404, "no such pod")
        asked = [b for (kind, n, _), b in self.c.objects.items() if kind == "poddisruptionbudget" and n == ns
                 and self.c.chosen(b["spec"]["selector"], pod)]
        if len(asked) > 1:
            raise ApiError(500, "This pod has more than one PodDisruptionBudget, which the eviction subresource does not support.")
        if asked and self.c.allowed(asked[0], ns) < 1:
            raise ApiError(429, "Cannot evict pod as it would violate the pod's disruption budget.")
        self.c.delete_pod(name, ns)

    def create_namespaced_config_map(self, ns, body):
        return self.c.create("configmap", ns, body)

    def delete_namespaced_config_map(self, name, ns):
        self.c.delete("configmap", name, ns)

    def create_namespaced_secret(self, ns, body):
        if "secret" in self.c.forbidden:
            raise ApiError(403, "secrets is forbidden")
        return self.c.create("secret", ns, body)

    def delete_namespaced_secret(self, name, ns):
        self.c.delete("secret", name, ns)

    def list_namespaced_event(self, ns, field_selector=None):
        return {"items": []}

    def list_namespaced_config_map(self, ns, label_selector=None):
        return _labelled(self.c.list("configmap", ns), label_selector)

    def create_namespaced_service_account(self, ns, body):
        return self.c.create("serviceaccount", ns, body)

    def delete_namespaced_service_account(self, name, ns):
        self.c.delete("serviceaccount", name, ns)

    def list_namespaced_service_account(self, ns, label_selector=None):
        return _labelled(self.c.list("serviceaccount", ns), label_selector)


class MovingRbac:
    def __init__(self, cluster) -> None:
        self.c = cluster

    def _make(self, kind, ns, body):
        if "rbac" in self.c.forbidden:
            raise ApiError(403, "cannot create roles")
        self.c.create(kind, ns, body)

    def create_namespaced_role(self, ns, body):
        self._make("role", ns, body)

    def create_namespaced_role_binding(self, ns, body):
        self._make("rolebinding", ns, body)

    def delete_namespaced_role(self, name, ns):
        self.c.delete("role", name, ns)

    def delete_namespaced_role_binding(self, name, ns):
        self.c.delete("rolebinding", name, ns)

    def list_namespaced_role(self, ns, label_selector=None):
        return _labelled(self.c.list("role", ns), label_selector)

    def list_namespaced_role_binding(self, ns, label_selector=None):
        return _labelled(self.c.list("rolebinding", ns), label_selector)


class MovingPolicy:
    def __init__(self, cluster) -> None:
        self.c = cluster

    def list_namespaced_pod_disruption_budget(self, ns):
        out = self.c.list("poddisruptionbudget", ns)
        for budget in out["items"]:
            budget["status"] = {"disruptionsAllowed": self.c.allowed(budget, ns)}
        return out


class MovingAutoscaling:
    def __init__(self, cluster) -> None:
        self.c = cluster

    def list_namespaced_horizontal_pod_autoscaler(self, ns):
        return self.c.list("hpa", ns)


class MovingBatch(_Batch):
    def list_namespaced_cron_job(self, ns, label_selector=None):
        return _labelled(self.c.list("cronjob", ns), label_selector)

    def create_namespaced_cron_job(self, ns, body):
        return self.c.create("cronjob", ns, body)

    cannot = None  # why no pod of ours starts here: (reason, message) as a machine reports it, or None
    running: set = set()
    trials: list = []

    def create_namespaced_job(self, ns, body):
        made = self.c.create("job", ns, body)
        if (body["metadata"].get("labels") or {}).get("sniffdog.io/undo-part") != "check":
            return made
        labels, spec = body["spec"]["template"]["metadata"]["labels"], body["spec"]["template"]["spec"]
        state, status = {"terminated": {"exitCode": 0}}, {"succeeded": 1}
        if self.cannot:
            state, status = {"waiting": dict(zip(("reason", "message"), self.cannot))}, {"active": 1}
        elif why := self.run(spec, ns):  # it has to get through: what fails is tried again, and then the Job has failed
            state, status = {"terminated": {"exitCode": 1, "message": why}}, {"conditions": [{"type": "Failed", "status": "True"}]}
        self.c.objects[("job", ns, body["metadata"]["name"])]["status"] = status
        self.trials = [{"metadata": {"name": f"{body['metadata']['name']}-x", "labels": labels}, "status": {
            "initContainerStatuses": [{"name": "undo-0", "image": spec["initContainers"][0]["image"], "state": state}]}}]
        return made

    def read_namespaced_job(self, name, ns):
        return self.c.get("job", name, ns)

    def patch_namespaced_job(self, name, ns, body):
        return self.c.patch("job", name, ns, body)

    def delete_namespaced_job(self, name, ns, propagation_policy=None):
        self.c.delete("job", name, ns)

    def delete_namespaced_cron_job(self, name, ns, propagation_policy=None):
        self.c.delete("cronjob", name, ns)

    def patch_namespaced_cron_job(self, name, ns, body):
        return self.c.patch("cronjob", name, ns, body)

    def read_namespaced_cron_job(self, name, ns):
        return self.c.get("cronjob", name, ns)

    def list_namespaced_job(self, ns, label_selector=None):
        return _labelled(self.c.list("job", ns), label_selector)

    def fire(self, name: str, ns: str = "shop") -> str | None:
        """Run a CronJob's pod as the cluster would when its time has come: every step in order, and none after one that
        failed. What stopped it, or None."""
        spec = self.c.objects[("cronjob", ns, name)]["spec"]
        assert not spec.get("suspend"), f"{name} is suspended"
        self.running = {name}
        return self.run(spec["jobTemplate"]["spec"]["template"]["spec"], ns)

    def run(self, job: dict, ns: str) -> str | None:
        """A pod of ours, one container after the other. What stopped it, or None."""
        files: dict = {}
        for volume in job.get("volumes") or []:
            files = (self.c.objects[("secret", ns, volume["secret"]["secretName"])]["stringData"] if "secret" in volume else
                     self.c.objects[("configmap", ns, volume["configMap"]["name"])]["data"])
        for step in [*job["initContainers"], *job["containers"]]:
            try:
                self._kubectl(step["args"], ns, files)
            except ApiError as exc:
                return str(exc)
        return None

    def _kubectl(self, args: list[str], ns: str, files: dict) -> None:
        c, verb = self.c, args[0]
        if verb == "replace":
            body = json.loads(files[args[args.index("-f") + 1].rsplit("/", 1)[-1]])
            c.replace(body["kind"].lower(), body["metadata"]["name"], ns, body)
            return
        kind = args[1].removesuffix("s")
        assert args[args.index("-n") + 1] == ns
        if verb == "patch":
            path = args[args.index("--patch-file") + 1] if "--patch-file" in args else ""
            assert ("--type=json" if path else "--type=merge") in args
            if path:  # what kubectl can read: see kube.for_kubectl
                assert (text := files[path.rsplit("/", 1)[-1]]) == for_kubectl(json.loads(text)), text[:200]
            c.patch(kind, args[2], ns, json.loads(files[path.rsplit("/", 1)[-1]] if path else args[args.index("-p") + 1]),
                    dry_run="--dry-run=server" in args)
        elif verb == "wait" and kind == "pod":  # until all of these are ready
            assert "--for=condition=Ready" in args and "--timeout=300s" in args
            end, asked = c.clock.t + 300, set(args[2:args.index("-n")])
            while not asked <= {p["metadata"]["name"] for p in c.pods if p["metadata"]["namespace"] == ns and ready(p) and not leaving(p)}:
                if c.clock.t >= end:
                    raise ApiError(408, "timed out waiting for the condition")
                c.clock.t += 5
                c.catch_up()
        elif verb == "wait":  # until the workload has this generation; here: whether it has it now
            now, wanted = c.get(kind, args[2], ns)["metadata"]["generation"], args[5].removeprefix("--for=jsonpath={.metadata.generation}=")
            if str(now) != wanted:
                raise ApiError(408, "timed out waiting for the condition")
        elif verb == "get":  # only to see whether kubectl gets through this template
            assert args[5] == "-o" and args[6].startswith("go-template-file=")
            try:
                go_template.run(files[args[6].rsplit("/", 1)[-1]], json.loads(json.dumps(c.get(kind, args[2], ns))))
            except go_template.Failed as exc:
                raise ApiError(400, f"error executing template: {exc}") from None
        elif verb == "delete" and "--dry-run=server" in args:
            assert kind == "pod" or all((kind, ns, n) in c.objects for n in args[2:args.index("-n")]), args
        elif verb == "delete" and kind == "pod":
            asked = args[args.index("-l") + 1].split(",")
            only = args[args.index("--field-selector") + 1].removeprefix("metadata.name=") if "--field-selector" in args else ""

            def meant(labels):
                return all(labels.get(p.split("!=")[0]) != p.split("!=")[1] if "!=" in p else
                           labels.get(p.split("=")[0]) == p.split("=")[1] for p in asked)

            for pod in [p for p in c.pods if p["metadata"]["namespace"] == ns and not leaving(p) and meant(p["metadata"]["labels"])
                        and only in ("", p["metadata"]["name"])]:
                c.delete_pod(pod["metadata"]["name"], ns)
            c.clock.t += c.stops_in + 1  # it waits until they are gone
            c.catch_up()
        elif verb == "delete":
            mine = [n for n in args[2:args.index("-n")] if kind == "cronjob" and n in self.running]
            assert not mine or mine == [args[args.index("-n") - 1]], f"it would be gone before the others: {args}"
            for name in args[2:args.index("-n")]:
                if (kind, ns, name) in c.objects:
                    c.delete(kind, name, ns)
        else:
            raise AssertionError(f"the timer runs something these tests do not know: {args}")


class Http:
    """The few plain requests `undo` makes, answered from a ``MovingCluster``: put in the place of ``kube.get_json`` and
    ``kube.request``."""

    KINDS = {"statefulsets": "statefulset", "daemonsets": "daemonset", "deployments": "deployment", "configmaps": "configmap",
             "services": "service", "horizontalpodautoscalers": "hpa"}

    def __init__(self, cluster: MovingCluster) -> None:
        self.c, self.asked = cluster, []

    def get_json(self, api, path, **kw):
        if path == "/version":
            return {"gitVersion": "v1.34.1"}
        parts = path.strip("/").split("/")
        ns, plural = parts[parts.index("namespaces") + 1: parts.index("namespaces") + 3]
        kind, name = self.KINDS[plural], parts[parts.index("namespaces") + 3:]
        return self.c.get(kind, name[0], ns) if name else self.c.list(kind, ns)

    def request(self, api, method, path, *, body=None, **kw):
        if "selfsubjectaccessreviews" in path:
            return 201, json.dumps({"status": {"allowed": True}}).encode()
        parts = path.strip("/").split("/")
        at = parts.index("namespaces")
        self.asked.append((method, path))
        try:
            if method == "PATCH":  # written the way Go does, which a test of a whole template depends on
                ops = json.loads(body)
                assert body == as_go_writes(ops), body[:200]
                new = self.c.patch(self.KINDS[parts[at + 2]], parts[at + 3], parts[at + 1], ops, "All" if kw.get("params") else None)
                return 200, json.dumps(new).encode()
            assert method == "PUT", method
            return 200, json.dumps(self.c.replace(self.KINDS[parts[at + 2]], parts[at + 3], parts[at + 1], body)).encode()
        except ApiError as exc:
            return exc.status, json.dumps({"message": str(exc)}).encode()


def _labelled(listed: dict, selector: str | None) -> dict:
    def fits(labels: dict) -> bool:
        for part in filter(None, (selector or "").split(",")):
            key, eq, value = part.partition("=")
            if labels.get(key) != value if eq else (key.lstrip("!") in labels) == key.startswith("!"):
                return False
        return True

    return {"items": [o for o in listed["items"] if fits(o["metadata"].get("labels") or {})]}


# ── what the pods read ───────────────────────────────────────────────────────

class Readings:
    """What Prometheus says about a ``MovingCluster``'s pods. ``level(pod, age)`` is a pod's memory; a pod that has just
    started has not filled its cache, as real ones have not, which is most of what it uses."""

    drift: Spread | None = Spread(0.04, 4.0, 5)
    keeps: float | None = None  # for how many seconds readings are kept

    def __init__(self, cluster: MovingCluster, level=None, metrics=("memory_working_set", "error_rate", "restart_count")) -> None:
        self.c, self.metrics = cluster, tuple(metrics)
        self.level = level or (lambda pod, age: 100.0)
        self.warm = 40.0
        self.errors = lambda pod: 0.0

    def _pods(self, entity: str) -> list[dict]:
        self.c.catch_up()
        if listed := _pods_in(entity):
            ns, names = listed
            return [p for p in self.c.pods if p["metadata"]["namespace"] == ns and p["metadata"]["name"] in names]
        ns, target = parse_k8s_entity(entity)
        return list(self.c.pods_of(target, ns).values())

    def value(self, metric: str, pod: dict) -> float | None:
        if metric not in self.metrics or not ready(pod):
            return None
        if metric == "error_rate":
            return self.errors(pod)
        if metric == "restart_count":
            return float(sum(s["restartCount"] for s in pod["status"]["containerStatuses"]))
        return self._memory(pod, self.c.at)

    def _memory(self, pod: dict, at: float) -> float:
        age = at - self.c.when[pod["metadata"]["uid"]]["born"]
        wobble = 1 + 0.004 * math.sin(at / 7 + len(pod["metadata"]["uid"]) + int(pod["metadata"]["uid"][4:]))
        return self.level(pod, age) * (0.35 + 0.65 * (1 - math.exp(-age / self.warm))) * wobble

    async def read_pods_ago(self, entity, metric, ago):
        self.c.catch_up()
        at, kept = self.c.at - ago, self.keeps
        ns, target = parse_k8s_entity(entity)
        if metric != "memory_working_set" or (kept is not None and ago > kept):
            return {}
        return {p["metadata"]["name"]: self._memory(p, at) for p in [*self.c.past, *self.c.pods]
                if p["metadata"]["name"].startswith(f"{kinds.plain(target)}-") and p["metadata"]["namespace"] == ns
                for t in [self.c.when[p["metadata"]["uid"]]] if t.get("ready", at + 1) <= at < t.get("gone", at + 1)}

    async def alist_metrics(self, entity):
        return [m for m in self.metrics if any(self.value(m, p) is not None for p in self._pods(entity))]

    async def read(self, entity, metric):
        seen = [v for p in self._pods(entity) if (v := self.value(metric, p)) is not None]
        if not seen:
            return None
        return sum(seen) if metric != "error_rate" else sum(seen) / len(seen)

    async def read_pods(self, entity, metric):
        return {p["metadata"]["name"]: v for p in self._pods(entity) if (v := self.value(metric, p)) is not None}

    async def read_levels(self, entity, metric, **window):
        return await self.read_pods(entity, metric)

    async def read_traffic(self, entity):
        return {}

    async def known_spread(self, entity, metric, **window):
        return Spread(0.03, 5.0, 6)

    async def known_drift(self, entity, metric, **window):
        return self.drift


# ── workloads to test on ─────────────────────────────────────────────────────

def _pod(name: str, image: str, env: dict | None, spec: dict) -> dict:
    return {"metadata": {"labels": {"app": name}}, "spec": {"containers": [
        {"name": "app", "image": image, "ports": [{"containerPort": 5432}],
         "env": [{"name": k, "value": v} for k, v in (env or {}).items()],
         "resources": {"limits": {"memory": "512Mi"}}}], **spec}}


def stateful_set(name="db", replicas=5, *, image="shop/db:2.0", env=None, start=0, policy="OrderedReady", partition=0,
                 **spec) -> dict:
    return {"metadata": {"name": name, "namespace": "shop", "labels": {"app": name}, "annotations": {}},
            "spec": {"replicas": replicas, "serviceName": name, "selector": {"matchLabels": {"app": name}},
                     "podManagementPolicy": policy, "template": _pod(name, image, env, {}),
                     "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {
                         "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "10Gi"}}}}],
                     "updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"partition": partition}},
                     **({"ordinals": {"start": start}} if start else {}), **spec}}


def daemon_set(name="agent", *, image="shop/agent:2.0", env=None, unavailable=1, **spec) -> dict:
    return {"metadata": {"name": name, "namespace": "shop", "labels": {"app": name}, "annotations": {}},
            "spec": {"selector": {"matchLabels": {"app": name}}, "template": _pod(name, image, env, {"hostNetwork": True}),
                     "updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": unavailable, "maxSurge": 0}},
                     **spec}}


def worker(name="mailer", replicas=6, *, image="shop/mailer:2.0", env=None, **spec) -> dict:
    """A queue worker: no Service sends it anything, so a copy would do real work twice."""
    return {"metadata": {"name": name, "namespace": "shop", "labels": {"app": name}, "annotations": {REVISION: "1"}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}}, "template": _pod(name, image, env, {}),
                     "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}},
                     "progressDeadlineSeconds": 600, "revisionHistoryLimit": 10, **spec}}
