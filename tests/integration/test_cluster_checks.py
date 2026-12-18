"""The cluster checks on a real cluster: silent while it is healthy, and each planted fault is named.

Needs a kind cluster with a control plane and two workers (CI's ``kind-cluster-checks`` job makes one). It breaks
DNS and stops a node, so it runs only where SNIFFDOG_BREAK_CLUSTER=1 says the cluster is disposable.
"""

import json
import os
import subprocess
import time

import pytest

from backend.harness.checks.base import NO_METRICS
from sniffdog import checkup, kit

pytestmark = pytest.mark.skipif(os.getenv("SNIFFDOG_BREAK_CLUSTER") != "1", reason="needs a disposable cluster")
PAUSE = "registry.k8s.io/pause:3.9"


def kubectl(*args: str, stdin: str | None = None) -> str:
    r = subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, f"kubectl {' '.join(args)}: {r.stderr}"
    return r.stdout


def check() -> dict:
    return checkup.check(kit.kube(quiet=True)).to_dict()


def serious(report: dict) -> list[dict]:
    return [f for f in report["findings"] if f["severity"] != "notice"]


def wait_for(found, seconds: int, what) -> dict:
    """Check again until ``found(report)``; fail with everything that was seen."""
    end = time.time() + seconds
    while True:
        report = check()
        if found(report):
            return report
        if time.time() > end:
            seen = "\n".join(f"  {f['severity']} {f['check']} {f['ref']}: {f['title']}" for f in report["findings"])
            pytest.fail(f"{what() if callable(what) else what} after {seconds}s. Findings:\n{seen}\nnot checked: {report['not_checked']}")
        time.sleep(5)


def meta(name: str, ns: str) -> dict:
    return {"name": name, "namespace": ns}


def deployment(ns: str, name: str = "web", *, replicas: int = 1, spec: dict | None = None, **container) -> dict:
    labels = {"app": name}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(name, ns), "spec": {
        "replicas": replicas, "selector": {"matchLabels": labels}, "progressDeadlineSeconds": 60, "template": {
            "metadata": {"labels": labels},
            "spec": {**(spec or {}), "containers": [{"name": "app", "image": PAUSE, **container}]}}}}


def service(ns: str, selector: dict, name: str = "web") -> dict:
    return {"apiVersion": "v1", "kind": "Service", "metadata": meta(name, ns),
            "spec": {"selector": selector, "ports": [{"port": 80}]}}


def claim(ns: str, storage_class: str) -> dict:
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta("data", ns), "spec": {
        "storageClassName": storage_class, "accessModes": ["ReadWriteOnce"],
        "resources": {"requests": {"storage": "1Gi"}}}}


def webhook() -> dict:
    """Nothing answers it, and it must: only objects in its own labelled namespace are affected."""
    return {"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingWebhookConfiguration",
            "metadata": {"name": "dead-policy"}, "webhooks": [{
                "name": "dead.policy.test", "admissionReviewVersions": ["v1"], "sideEffects": "None",
                "failurePolicy": "Fail", "timeoutSeconds": 2,
                "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "f-webhook"}},
                "rules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}],
                "clientConfig": {"service": {"name": "gone", "namespace": "f-webhook", "path": "/"}}}]}


# fault namespace -> (the area that must name it, what to plant)
FAULTS: dict[str, tuple[str, list[dict]]] = {
    "f-selector": ("network", [deployment("f-selector"), service("f-selector", {"app": "wbe"})]),
    "f-toobig": ("scheduling", [deployment("f-toobig", resources={"requests": {"cpu": "900"}})]),
    "f-affinity": ("scheduling", [deployment("f-affinity", spec={"nodeSelector": {"disk": "none-has-this"}})]),
    "f-storage": ("storage", [claim("f-storage", "no-such-class"), deployment("f-storage", spec={
        "volumes": [{"name": "d", "persistentVolumeClaim": {"claimName": "data"}}]})]),
    "f-config": ("storage", [deployment("f-config", spec={
        "volumes": [{"name": "c", "configMap": {"name": "not-there"}}]},
        volumeMounts=[{"name": "c", "mountPath": "/etc/app"}])]),  # the kubelet ignores a volume nothing mounts
    "f-image": ("rollouts", [deployment("f-image", image="registry.k8s.io/pause:no-such-tag")]),
    "f-crash": ("rollouts", [deployment("f-crash", image="busybox:1.36", command=["sh", "-c", "exit 3"])]),
    "f-quota": ("scheduling", [
        {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": meta("q", "f-quota"), "spec": {"hard": {"pods": "0"}}},
        deployment("f-quota")]),
    "f-pdb": ("rollouts", [deployment("f-pdb", replicas=2), {
        "apiVersion": "policy/v1", "kind": "PodDisruptionBudget", "metadata": meta("web", "f-pdb"),
        "spec": {"maxUnavailable": 0, "selector": {"matchLabels": {"app": "web"}}}}]),
    "f-job": ("jobs", [{"apiVersion": "batch/v1", "kind": "Job", "metadata": meta("import", "f-job"), "spec": {
        "backoffLimit": 0, "template": {"spec": {"restartPolicy": "Never", "containers": [
            {"name": "app", "image": "busybox:1.36", "command": ["false"]}]}}}}]),
    "f-account": ("access", [deployment("f-account", spec={"serviceAccountName": "nobody-made-this"})]),
    "f-webhook": ("control_plane", [webhook()]),
}


def names_it(report: dict, ns: str, area: str) -> bool:
    """Some serious finding of that area is about this namespace, by its ref or in its words."""
    return any(f["area"] == area and (ns in json.dumps(f) or (ns == "f-webhook" and "dead" in json.dumps(f)))
               for f in serious(report))


def test_the_checks_on_a_real_cluster():
    # 1. healthy: everything could be checked, and nothing is wrong
    kubectl("-n", "kube-system", "rollout", "status", "deploy/coredns", "--timeout=120s")
    kubectl("wait", "node", "--all", "--for=condition=Ready", "--timeout=120s")
    report = check()
    assert serious(report) == [], json.dumps(serious(report), indent=1)
    blind = [n for n in report["not_checked"] if n["why"] != NO_METRICS]  # this cluster has no Prometheus
    assert blind == []

    # 2. every fault at once, each in its own namespace, and healthy neighbours that must stay out of it
    quiet = ["ok-web", "ok-zero", "ok-done"]
    items = [{"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": n}} for n in [*FAULTS, *quiet]]
    kubectl("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
    planted = [o for _, objects in FAULTS.values() for o in objects]
    planted += [deployment("ok-web", replicas=2), service("ok-web", {"app": "web"}), deployment("ok-zero", replicas=0),
                service("ok-zero", {"app": "web"}),
                {"apiVersion": "batch/v1", "kind": "Job", "metadata": meta("done", "ok-done"), "spec": {"template": {
                    "spec": {"restartPolicy": "Never", "containers": [
                        {"name": "app", "image": "busybox:1.36", "command": ["true"]}]}}}}]
    kubectl("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": planted}))
    waiting = {ns: area for ns, (area, _) in FAULTS.items()}

    def all_named(report: dict) -> bool:
        for ns in [n for n, area in waiting.items() if names_it(report, n, area)]:
            print(f"named after the plant: {ns}")
            del waiting[ns]
        return not waiting

    # a check may give a new object a few minutes before it calls it stuck
    end = wait_for(all_named, 660, lambda: f"not named: {waiting}")
    print(f"{len(end['findings'])} findings for {len(FAULTS)} faults:")
    for f in end["findings"]:
        print(f"  {f['severity']} {f['area']}/{f['check']} {f['ref']}: {f['title']} | {f['cause'][:160]}")
    for ns in quiet:
        assert not [f for f in serious(end) if ns in json.dumps(f)], f"{ns} is healthy"
    kubectl("delete", "validatingwebhookconfiguration", "dead-policy")
    kubectl("delete", "ns", *FAULTS, "--wait=false")

    # 3. a node that stops answering
    node = next(n for n in kubectl("get", "nodes", "-o", "name").split() if n.endswith("worker2")).split("/")[1]
    subprocess.run(["docker", "stop", node], check=True, capture_output=True, timeout=120)
    try:
        wait_for(lambda r: any(f["area"] == "nodes" and node in json.dumps(f) for f in serious(r)), 240,
                 f"{node} is down and no node finding says so")
    finally:
        subprocess.run(["docker", "start", node], check=True, capture_output=True, timeout=120)

    # 4. cluster DNS gone
    kubectl("-n", "kube-system", "scale", "deploy/coredns", "--replicas=0")
    down = wait_for(lambda r: any(f["area"] == "dns" and f["severity"] == "broken" for f in r["findings"]), 120,
                    "cluster DNS is gone and nothing says so")
    assert down["findings"][0]["severity"] == "broken"
