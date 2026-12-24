"""Test copies in a company's cluster, on a real control plane: python tests/control_plane/check_copies.py [version] [journey ...]

The rules, quotas, limits and security levels are those of the real API server, and its controllers make the pods. The nodes and
Prometheus are stand-ins (see plane.py)."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

import check_parts as run  # noqa: E402
from plane import until  # noqa: E402

from backend.harness import FixHarness  # noqa: E402
from backend.harness.causal import CausalConfig  # noqa: E402
from backend.harness.executors import K8sDeploymentExecutor  # noqa: E402
from backend.harness.referee import Referee  # noqa: E402

GIT = {"app.kubernetes.io/instance": "shop", "argocd.argoproj.io/instance": "shop", "helm.sh/chart": "web-1"}


def web(j, replicas=5, labels=None, **spec):
    """A web service with a Service in front of it, as a copy test needs it."""
    j.admin("POST", f"/api/v1/namespaces/{j.ns}/services", {"metadata": {"name": "web"}, "spec": {
        "selector": {"app": "web"}, "ports": [{"port": 80, "targetPort": 8080}]}})
    j.make("web", replicas, **spec)
    if labels:
        j.admin("PATCH", j.path("web"), {"metadata": {"labels": labels}}, kind="application/merge-patch+json")
        j.was = j.obj()


def copies(j):
    return [d for d in j.admin("GET", f"/apis/apps/v1/namespaces/{j.ns}/deployments")["items"] if d["metadata"]["name"] != "web"]


def nothing_left(j):
    j.check(until(lambda: not copies(j), 30), "the copies are gone", [d["metadata"]["name"] for d in copies(j)])
    jobs = j.admin("GET", f"/apis/batch/v1/namespaces/{j.ns}/jobs")["items"]
    j.check(not jobs, "and so is their clock", [x["metadata"]["name"] for x in jobs])
    j.check(j.obj()["spec"] == j.was["spec"], "the workload itself was never changed")


async def watched(j, look):
    """Approve, and look at the cluster every second while the test runs. Returns (the outcome, what was seen)."""
    seen, on = [], [True]

    def eyes():
        while on[0]:
            try:
                seen.append((time.time(), look()))
            except Exception:  # noqa: BLE001 - things come and go
                pass
            time.sleep(0.7)

    t = threading.Thread(target=eyes, daemon=True)
    t.start()
    try:
        return await j.approve(), seen
    finally:
        on[0] = False
        t.join(3)


async def owner_rule(j):
    """Every Deployment needs an owner label: the copies wear it, and nothing that Argo CD or Helm look for"""
    web(j, labels={"owner": "payments", **GIT})
    rule = {"metadata": {"name": f"{j.ns}-owner"}, "spec": {"failurePolicy": "Fail", "matchConstraints": {"resourceRules": [
        {"apiGroups": ["apps"], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["deployments"]}]}, "validations": [
        {"expression": "has(object.metadata.labels) && 'owner' in object.metadata.labels", "message": "every Deployment needs an owner label"}]}}
    at = "/apis/admissionregistration.k8s.io/v1/validatingadmissionpolicies"
    j.admin("POST", at, rule)
    j.admin("POST", at.replace("policies", "policybindings"), {"metadata": {"name": f"{j.ns}-owner"}, "spec": {
        "policyName": f"{j.ns}-owner", "validationActions": ["Deny"], "matchResources": {"namespaceSelector": {"matchLabels": {
            "kubernetes.io/metadata.name": j.ns}}}}})
    time.sleep(5)
    r = await j.submit(env={"CACHE_MB": "60"})
    j.check(r["verification"] == "causal", "it is tested on copies", r)
    done, seen = await watched(j, lambda: [d["metadata"]["labels"] for d in copies(j)])
    worn = [labels for _, all_ in seen for labels in all_]
    j.check(worn and all(x.get("owner") == "payments" for x in worn), "each copy has the owner", worn[:2])
    j.check(not any(set(GIT) & set(x) for x in worn), "and no label that a deploy tool reads", worn[:2])
    j.check(done["outcome"] == "confirmed", "the fix is proven", done)
    nothing_left(j)


async def small_quota(j):
    """A quota with room for one copy a side: that many run, and it is said"""
    web(j)
    j.admin("POST", f"/api/v1/namespaces/{j.ns}/resourcequotas", {"metadata": {"name": "compute"}, "spec": {"hard": {"limits.memory": "4200Mi"}}})
    until(lambda: (j.admin("GET", f"/api/v1/namespaces/{j.ns}/resourcequotas/compute").get("status") or {}).get("used"), 20)
    r = await j.submit(env={"CACHE_MB": "60"})
    j.check(r["verification"] == "causal" and r["copies"]["copies"] == 1, "one copy a side is planned", r)
    j.check("the quota compute has" in r["copies"].get("narrow", ""), "and why not more", r["copies"])
    done, seen = await watched(j, lambda: [(d["spec"]["replicas"], (d.get("status") or {}).get("availableReplicas") or 0) for d in copies(j)])
    j.check(any(len(x) == 2 and all(up == 1 for _, up in x) for _, x in seen), "both ran", seen[-3:])
    j.told.append(f"  {done['verdict']['sentence']}")
    nothing_left(j)


async def full_quota(j):
    """No room for any copy: said with numbers, and its own pods are offered instead"""
    web(j)
    j.admin("POST", f"/api/v1/namespaces/{j.ns}/resourcequotas", {"metadata": {"name": "compute"}, "spec": {"hard": {"limits.memory": "2600Mi"}}})
    until(lambda: (j.admin("GET", f"/api/v1/namespaces/{j.ns}/resourcequotas/compute").get("status") or {}).get("used"), 20)
    r = await j.submit(env={"CACHE_MB": "60"})
    j.check(r["verification"] == "part", "some of its own pods first", r)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed", "and that works within the quota", done)


async def size_limit(j):
    """A change above the size limit of the namespace is refused at once, one below it is not"""
    web(j)
    j.admin("POST", f"/api/v1/namespaces/{j.ns}/limitranges", {"metadata": {"name": "sizes"}, "spec": {"limits": [
        {"type": "Container", "max": {"memory": "512Mi"}}]}})
    time.sleep(2)
    change = {"container": "app", "resources": {"limits": {"memory": "1Gi"}}}
    r = await j.ref.submit(run.Submission(workload={"namespace": j.ns, "deployment": "web"}, change=[change], claim={
        "metric": "memory_working_set", "direction": "down", "min_effect_pct": 15, "within_seconds": 90}), j.agent)
    said = j.ref.view(r["submission_id"])["sentence"]
    j.check(said == f"Blocked: {j.ns}/web can't have this change: maximum memory usage per Container is 512Mi, but limit is 1Gi. Nothing was "
                    "changed.", "blocked, in the cluster's own words", said)
    r = await j.submit(env={"CACHE_MB": "60"})
    j.check(r["status"] == "awaiting_approval", "a change within the limit waits for a person", r)


async def security_level(j):
    """The namespace has become stricter than its pods: no test takes one away, because none would come back"""
    web(j)
    j.admin("PATCH", f"/api/v1/namespaces/{j.ns}", {"metadata": {"labels": {"pod-security.kubernetes.io/enforce": "restricted"}}},
            kind="application/merge-patch+json")
    time.sleep(2)
    r = await j.submit(env={"CACHE_MB": "60"})
    said = j.ref.view(j.sid)["sentence"]
    j.check(r["status"] == "blocked" and "violates PodSecurity" in said and "does not come back" in said, "blocked, with the reason", said)
    j.check(j.settled(), "every pod still runs", j.pods())


async def important(j):
    """A business-critical workload: its copies have no right to push others out, and what was tested counts as what ships"""
    try:
        j.admin("POST", "/apis/scheduling.k8s.io/v1/priorityclasses", {"metadata": {"name": "critical"}, "value": 1000000})
    except Exception:  # noqa: BLE001 - another run made it
        pass
    template = j.template("web")
    template["spec"]["priorityClassName"] = "critical"
    web(j, template=template)
    await j.submit(env={"CACHE_MB": "60"})
    ranks = lambda: {p["metadata"]["name"]: p["spec"].get("priority") for p in j.admin(  # noqa: E731
        "GET", f"/api/v1/namespaces/{j.ns}/pods?labelSelector=app%3Dweb")["items"]}
    done, seen = await watched(j, ranks)
    late = [x for _, x in seen if len(x) > 5]
    j.check(late and all(v == (0 if "-sd" in k else 1000000) for x in late for k, v in x.items()), "the copies' pods have no rank", late[:1])
    j.check(done["outcome"] == "confirmed", "the fix is proven", done)
    nothing_left(j)


async def never_starts(j):
    """An image that crashes: not proven, with the reason, long before the five minutes are over"""
    web(j)
    await j.submit(image="shop/broken:2")
    began = time.time()
    done = await j.approve()
    said = done["verdict"]["sentence"]
    j.check(done["outcome"] == "refuted" and "the copy with the fix never started: CrashLoopBackOff" in said, "not proven, and why", said)
    j.check(time.time() - began < 200, "in good time", time.time() - began)
    nothing_left(j)


async def autoscaler(j):
    """An autoscaler takes pods of the workload away while the copies help: the last copy leaves when they are back"""
    web(j)
    await j.submit(env={"CACHE_MB": "60"})
    began, events = time.time(), []

    def size(n):
        j.admin("PATCH", j.path("web"), {"spec": {"replicas": n}}, kind="application/merge-patch+json")
        events.append((time.time(), n))

    def scaler():  # as the real one: it counts every pod with these labels, and wants five in all or two of its own
        while time.time() - began < 400:
            time.sleep(1.5)
            up = sum((d.get("status") or {}).get("availableReplicas") or 0 for d in copies(j))
            if up >= 4 and not events:
                time.sleep(10)
                size(2)
            elif events and events[-1][1] == 2 and up <= 1:
                time.sleep(12)
                size(5)
                return

    t = threading.Thread(target=scaler, daemon=True)
    t.start()
    look = lambda: ({d["metadata"]["labels"]["sniffdog.io/arm"]: d["spec"]["replicas"] for d in copies(j)},  # noqa: E731
                    (j.obj().get("status") or {}).get("availableReplicas") or 0)
    done, seen = await watched(j, look)
    t.join(5)
    alone = [own for at, (arms, own) in seen if not arms and events and at > events[0][0]]
    last = [arms for _, (arms, own) in seen if arms and own < 5]
    j.check(events and events[0][1] == 2, "it did take pods away", events)
    j.check({"baseline": 1} in last, "one unchanged copy stayed", last[-3:])
    j.check(all(own >= 5 for own in alone), "until the workload had all of its pods again", alone[:5])
    j.check(done["outcome"] == "confirmed", "the fix is proven", done)
    j.was["spec"]["replicas"] = 5
    nothing_left(j)


async def reader_submits(j):
    """An agent whose account may only read submits; a person whose account may more runs the test"""
    j.admin("POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{j.ns}/rolebindings", {"metadata": {"name": "eve"}, "subjects": [
        {"kind": "User", "name": "eve", "apiGroup": "rbac.authorization.k8s.io"}], "roleRef": {
        "kind": "ClusterRole", "name": "view", "apiGroup": "rbac.authorization.k8s.io"}})
    web(j)
    reads = FixHarness(j.h.memory, [], j.h.metrics, K8sDeploymentExecutor.on(j.plane.client("eve")), poll_interval=2.0,
                       causal=CausalConfig(batch_seconds=10, warmup_seconds=20))
    theirs, mine = Referee(reads, workspace=j.ref.workspace), j.ref
    j.ref = theirs
    r = await j.submit(env={"CACHE_MB": "60"})
    j.ref = mine
    j.check(r["status"] == "awaiting_approval" and r["verification"] == "causal", "it waits for a person", r)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed", "and is proven with the person's account", done)
    nothing_left(j)


run.JOURNEYS = [owner_rule, small_quota, full_quota, size_limit, security_level, important, never_starts, autoscaler, reader_submits]
run.USERS = {"admin": ("admin", "system:masters"), "sam": ("sam", ""), "eve": ("eve", "")}

if __name__ == "__main__":
    assert asyncio
    os._exit(run.main())
