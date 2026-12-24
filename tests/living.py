"""A pretend cluster that lives: what is asked of it happens. Deployments get their pods, a new version replaces the old one,
jobs finish, and a Prometheus measures what each pod does, so that a whole test of a fix can run against it: the program is the
real one, only the cluster is not.

    with Living() as cluster:
        cluster.shop()          # payments runs out of memory because CACHE_MB is too large for its limit
        ...

As a process of its own (it prints the kubeconfig to use, and runs until it is stopped):  python -m tests.living
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time

import backend.harness.executors  # noqa: F401 - what a quantity means: loaded now, and not while somebody waits for an answer
from backend.harness.casualties import mebibytes

from .pretend import Pretend, _owner, iso, made_up, template_hash


class Living(Pretend):
    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.starts_in = 0.5  # seconds until a pod is ready
        self.dies_after = 8.0  # seconds until a pod that needs more memory than its limit is killed
        self._starting: dict[tuple[str, str], float] = {}
        self._lived: dict[tuple[str, str], float] = {}  # since when each pod that was started here has been running
        self.with_prometheus(self._measure)
        threading.Thread(target=self._live, daemon=True).start()

    def shop(self) -> None:
        """payments (its cache is too large for its memory limit, so it is killed every few minutes) and web, which is fine."""
        self.node()
        self.workload("shop", "payments", replicas=2, env=[{"name": "CACHE_MB", "value": "230"}])
        self.workload("shop", "web", replicas=2)
        for (ns, name), pod in self.objects[("v1", "pods")].items():
            if name.startswith("payments-"):
                state = pod["status"]["containerStatuses"][0]
                state.update(restartCount=7, lastState={"terminated": {"reason": "OOMKilled", "exitCode": 137, "startedAt": iso(700), "finishedAt": iso(200)}})
                self.logs[f"{ns}/{name}"] = "loading the cache (230 MB)\nserving\n"

    # ── what the pods do ──

    def _live(self) -> None:
        while not self._closed.wait(0.1):
            with self.lock:
                for (version, plural), step in ((("apps/v1", "deployments"), self._roll), (("batch/v1", "jobs"), self._work)):
                    for obj in list(self.objects.get((version, plural), {}).values()):
                        step(obj)
                self._sweep()

    def _roll(self, dep: dict) -> None:
        ns, name, spec = dep["metadata"]["namespace"], dep["metadata"]["name"], dep["spec"]
        template, want = spec["template"], spec.get("replicas", 1)
        sets = [r for r in self.objects.get(("apps/v1", "replicasets"), {}).values() if self._owned(r, dep)]
        mine = next((r for r in sets if _same(r["spec"]["template"], template)), None)
        if mine is None:
            digest = template_hash(json.dumps(template, sort_keys=True))
            labels = {**(template["metadata"].get("labels") or {}), "pod-template-hash": digest}
            revision = 1 + max((int(r["metadata"]["annotations"]["deployment.kubernetes.io/revision"]) for r in sets), default=0)
            mine = self.add("apps/v1", "replicasets", {
                "metadata": {"name": f"{name}-{digest}", "namespace": ns, "labels": labels, "ownerReferences": [_owner("Deployment", dep)],
                             "annotations": {"deployment.kubernetes.io/revision": str(revision)}, "creationTimestamp": iso()},
                "spec": {"replicas": want, "selector": {"matchLabels": labels}, "template": copy.deepcopy(template)}, "status": {"replicas": want}})
            dep["metadata"].setdefault("annotations", {})["deployment.kubernetes.io/revision"] = str(revision)
        pods = self.objects.setdefault(("v1", "pods"), {})
        have = [p for p in list(pods.values()) if self._owned(p, mine)]
        for old in sets:
            if old is not mine:
                old["spec"]["replicas"] = 0
                for p in [p for p in list(pods.values()) if self._owned(p, old)]:
                    del pods[(ns, p["metadata"]["name"])]
        for p in have[want:]:
            del pods[(ns, p["metadata"]["name"])]
        for i in range(len(have), want):
            pod = f"{mine['metadata']['name']}-{made_up(int(hashlib.sha256(f'{mine}{i}{time.time()}'.encode()).hexdigest()[:8], 16) % 100_000)}"
            self.pod(ns, pod, mine, mine["spec"]["template"])
            self._starting[(ns, pod)] = time.time() + self.starts_in
            self._ready(pods[(ns, pod)], False)
        have = [p for p in pods.values() if self._owned(p, mine)]
        for p in have:
            key = (ns, p["metadata"]["name"])
            if self._starting.get(key, 0) and time.time() >= self._starting[key]:
                del self._starting[key]
                if any(word in p["spec"]["containers"][0].get("image", "") for word in ("does-not-exist", "nosuch")):
                    p["status"]["containerStatuses"][0]["state"] = {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}}
                    self._lists.clear()
                else:
                    self._ready(p, True)
                    self._lived[key] = time.time()
            elif key in self._lived and self._needs(p) > self._limit(p) and time.time() - self._lived[key] > self.dies_after:
                self._killed(p)
                self._lived.pop(key)
                self._starting[key] = time.time() + 2.0  # and is started again
        ready = sum(p["status"]["conditions"][-1]["status"] == "True" for p in have)
        status = {"observedGeneration": dep["metadata"].get("generation") or 1, "replicas": len(have), "updatedReplicas": len(have), "readyReplicas": ready,
                  "availableReplicas": ready, "conditions": [
                      {"type": "Available", "status": "True" if ready >= want else "False", "lastTransitionTime": iso(900)},
                      {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable", "lastUpdateTime": iso(900)}]}
        if {k: v for k, v in (dep.get("status") or {}).items() if k != "conditions"} != {k: v for k, v in status.items() if k != "conditions"}:
            dep["status"] = status
            self._lists.clear()

    def _killed(self, pod: dict) -> None:
        """More memory than its limit lets it have: the machine ends it."""
        self._ready(pod, False)
        pod["status"]["phase"] = "Running"
        state = pod["status"]["containerStatuses"][0]
        state.update(restartCount=(state.get("restartCount") or 0) + 1, state={"waiting": {"reason": "CrashLoopBackOff"}}, lastState={
            "terminated": {"reason": "OOMKilled", "exitCode": 137, "startedAt": iso(self.dies_after), "finishedAt": iso()}})

    @staticmethod
    def _needs(pod: dict) -> float:
        env = {e["name"]: e.get("value") for e in pod["spec"]["containers"][0].get("env") or []}
        return 12.0 + float(env.get("CACHE_MB") or 40)

    @staticmethod
    def _limit(pod: dict) -> float:
        limits = (pod["spec"]["containers"][0].get("resources") or {}).get("limits") or {}
        return mebibytes(limits.get("memory") or "256Mi") or 256.0

    def _ready(self, pod: dict, yes: bool) -> None:
        pod["status"]["conditions"][-1]["status"] = "True" if yes else "False"
        pod["status"]["phase"] = "Running" if yes else "Pending"
        state = pod["status"]["containerStatuses"][0]
        state.update(ready=yes, started=yes, state={"running": {"startedAt": iso()}} if yes else {"waiting": {"reason": "ContainerCreating"}})
        pod["metadata"]["creationTimestamp"] = pod["status"]["startTime"] = iso() if not yes else pod["metadata"]["creationTimestamp"]
        self._lists.clear()

    def _work(self, job: dict) -> None:
        if not (job.get("status") or {}).get("completionTime"):
            job["status"] = {"succeeded": 1, "completionTime": iso(), "conditions": [{"type": "Complete", "status": "True"}]}
            self._lists.clear()

    def _sweep(self) -> None:
        """What belonged to something that is gone goes too."""
        alive = {o["metadata"]["uid"] for kind in self.objects.values() for o in kind.values()}
        for plural in (("apps/v1", "replicasets"), ("v1", "pods")):
            for key, obj in list(self.objects.get(plural, {}).items()):
                owners = obj["metadata"].get("ownerReferences") or []
                if owners and owners[0]["uid"] not in alive:
                    del self.objects[plural][key]
                    self._lists.clear()

    @staticmethod
    def _owned(obj: dict, owner: dict) -> bool:
        return any(r["uid"] == owner["metadata"]["uid"] for r in obj["metadata"].get("ownerReferences") or [])

    # ── what is measured ──

    def _value(self, metric: str, pod: dict) -> float:
        """What one pod shows, from its settings: memory follows CACHE_MB, everything else is steady."""
        limit, state = self._limit(pod), pod["status"]["containerStatuses"][0]
        noise = (int(hashlib.sha256(f"{pod['metadata']['name']}{metric}{time.time() // 5}".encode()).hexdigest()[:4], 16) / 65535 - 0.5) / 50
        used = min(limit * 0.97, self._needs(pod))
        again = float(state.get("restartCount") or 0) if self._needs(pod) > limit else 0.0
        base = {"memory_pct": 100 * used / limit, "memory_mb": used, "restarts": again, "errors": 0.4, "traffic": 20.0, "p99": 180.0, "cpu": 22.0}[metric]
        return base * (1 + noise)

    def _measure(self, path: str, params: dict):
        query, now = params.get("query", ""), time.time()
        if path.endswith(("/metadata", "/labels", "/values", "/series")):
            return []
        metric = next((m for words, m in (("memory_working_set_bytes", "memory_pct" if "resource_limits" in query else "memory_mb"), ("restarts_total", "restarts"),
                                          ("5..", "errors"), ("duration_seconds_bucket", "p99"), ("http_requests_total", "traffic"),
                                          ("network_receive", "traffic"), ("cpu_usage", "cpu")) if words in query), None)
        wanted, ns = re.search(r'pod=~"([^"]*)"', query), re.search(r'namespace="([^"]*)"', query)
        if query.startswith("count(") and wanted is None and re.search("container_memory_working_set_bytes|kube_pod_container_resource_limits", query):
            return {"resultType": "vector", "result": [{"metric": {}, "value": [now, str(len(self.objects.get(("v1", "pods"), {})))]}]}  # they are there
        if metric is None or wanted is None:
            return None
        with self.lock:
            pods = [p for (space, name), p in self.objects.get(("v1", "pods"), {}).items()
                    if (ns is None or space == ns.group(1)) and re.fullmatch(wanted.group(1).replace("\\\\", "\\"), name) and p["status"]["phase"] == "Running"]
            each = {p["metadata"]["name"]: self._value(metric, p) for p in pods}
        if not each:
            return None
        apart = re.search(r"by \([^)]*\bpod\b", query) is not None
        total = sum(each.values()) if metric in ("traffic", "restarts") else sum(each.values()) / len(each)
        rows = [({"pod": n}, v) for n, v in each.items()] if apart else [({}, total)]
        if path.endswith("query_range"):
            step = max(15.0, float(re.sub(r"[^\d.]", "", params.get("step") or "60") or 60))
            times = [now - step * i for i in range(min(60, int((now - float(params.get("start") or now - 3600)) / step) + 1))][::-1]
            return {"resultType": "matrix", "result": [{"metric": m, "values": [[t, str(v)] for t in times]} for m, v in rows]}
        return {"resultType": "vector", "result": [{"metric": m, "value": [now, str(v)]} for m, v in rows]}


def _same(a: dict, b: dict) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def main() -> None:
    with Living() as c:
        c.shop()
        print(f"KUBECONFIG={c.kubeconfig}\nserver: {c.url}", flush=True)
        try:
            c._closed.wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
