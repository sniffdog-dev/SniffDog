"""A practice incident: something real to investigate, fix and prove, when nothing is broken.

It is created in its own namespace, `sniffdog-practice`: a checkout service whose response cache is sized too large
for its pod, so it sits at about 90% of its memory limit, and a caller that sends it steady traffic. The real fix is a
smaller cache (CACHE_MB). Raising the limit only moves the metric by itself, and a restart changes nothing, which
the verdict says. Nothing outside the namespace is touched, and `stop` removes only a namespace Sniffdog marked as
its own.

It is a good guest: its pods keep the strictest Pod Security level (`restricted`), can reach nothing but each other, may only
take so much, and end by themselves after a few hours, because they belong to a Job that Kubernetes ends then. Where the
cluster's own rules still don't let it run, nothing of it stays, and the reason is said.
"""

from __future__ import annotations

import json
import os
import time
from typing import Callable

from backend.harness import kube

NAMESPACE = "sniffdog-practice"
MARK = "sniffdog.dev/practice"
CACHE_MB = 260  # with Python and a 16 MB response, about 90% of LIMIT: sized for a laptop's kind cluster
LIMIT = "320Mi"
# Docker's official image from a registry that does not count pulls; the same tag from your own registry works as well
IMAGE = os.getenv("SNIFFDOG_PRACTICE_IMAGE", "public.ecr.aws/docker/library/python:3.12-alpine")
HOURS = 4
SLEEP: Callable[[float], None] = time.sleep
ASK = (f"checkout in namespace {NAMESPACE} sits at about 90% of its memory limit; find out why and fix it "
       "(it's a practice incident)")
ELSEWHERE = "It runs in a cluster of your own (`kind create cluster`), and `sniffdog demo` shows a recorded incident without one."

SERVER = """\
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

cache_mb = int(os.environ.get("CACHE_MB", "32"))
print(f"checkout: allocating a {cache_mb} MB response cache (CACHE_MB)", flush=True)
cache = os.urandom(cache_mb * 1024 * 1024)  # random bytes, kept: the pages are really resident
print("checkout: ready; cache hit rate over the last hour 3%", flush=True)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        scratch = os.urandom(16 * 1024 * 1024)  # each request builds a 16 MB response, then frees it
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok" if scratch else b"no")

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8080), Handler).serve_forever()
"""

# by address, not by name: then no pod needs a way out to the cluster's DNS
CALLER = """\
import os, time, urllib.request
url = f"http://{os.environ['CHECKOUT_SERVICE_HOST']}:{os.environ['CHECKOUT_SERVICE_PORT']}/"
while True:
    try:
        urllib.request.urlopen(url, timeout=2).read()
    except OSError:
        pass
    time.sleep(0.2)
"""

_PART = {"app.kubernetes.io/part-of": NAMESPACE}


def _deployment(name: str, container: dict, ours_to_choose: bool) -> dict:
    labels = {"app": name, **_PART}
    pod = {"automountServiceAccountToken": False,
           "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"},
                               **({"runAsUser": 65534} if ours_to_choose else {})},
           "containers": [{**container, "image": IMAGE, "securityContext": {
               "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}]}
    if name == "checkout":
        pod["volumes"] = [{"name": "code", "configMap": {"name": "checkout-code"}}]
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "labels": labels},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": labels}, "spec": pod}}}


def around(ns: str = NAMESPACE) -> list[tuple[str, dict]]:
    """(API path to POST to, object) of what is there before anything runs: the walls, the limits, and the clock."""
    from backend.harness.executors import timer_body

    core, meta = f"/api/v1/namespaces/{ns}", {"namespace": ns, "labels": _PART}
    clock = timer_body("practice-clock", ns, dict(_PART), "", {"containers": [{"image": IMAGE}]}, HOURS * 3600)
    clock["metadata"]["annotations"] = {"sniffdog.io/purpose": "ends the practice incident when its time is up; it runs no pods"}
    among = [{"podSelector": {}}]
    return [
        ("/api/v1/namespaces", {"apiVersion": "v1", "kind": "Namespace", "metadata": {
            "name": ns, "labels": {**_PART, "pod-security.kubernetes.io/enforce": "restricted"}, "annotations": {MARK: "true"}}}),
        (f"/apis/networking.k8s.io/v1/namespaces/{ns}/networkpolicies", {
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy", "metadata": {"name": "only-each-other", **meta},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"], "ingress": [{"from": among}], "egress": [{"to": among}]}}),
        (f"{core}/resourcequotas", {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "small", **meta}, "spec": {"hard": {
            "pods": "12", "requests.memory": "2Gi", "persistentvolumeclaims": "0", "services.loadbalancers": "0", "services.nodeports": "0"}}}),
        (f"{core}/limitranges", {"apiVersion": "v1", "kind": "LimitRange", "metadata": {"name": "small", **meta}, "spec": {"limits": [
            {"type": "Container", "defaultRequest": {"memory": "64Mi"}}]}}),
        (f"/apis/batch/v1/namespaces/{ns}/jobs", clock)]


def objects(ns: str = NAMESPACE, ours_to_choose: bool = True) -> list[tuple[str, dict]]:
    """(API path to POST to, object) of the incident itself. ``ours_to_choose``: whether a pod may say which user it runs as."""
    core, apps = f"/api/v1/namespaces/{ns}", f"/apis/apps/v1/namespaces/{ns}"
    checkout = {"name": "app", "command": ["python", "-u", "/code/server.py"],
                "env": [{"name": "CACHE_MB", "value": str(CACHE_MB)}],
                "ports": [{"name": "http", "containerPort": 8080}],
                "resources": {"requests": {"memory": "96Mi", "cpu": "50m"}, "limits": {"memory": LIMIT, "cpu": "1"}},
                "volumeMounts": [{"name": "code", "mountPath": "/code"}]}
    shopper = {"name": "caller", "command": ["python", "-u", "-c", CALLER],
               "resources": {"requests": {"memory": "24Mi", "cpu": "10m"}, "limits": {"memory": "64Mi", "cpu": "200m"}}}
    return [
        (f"{core}/configmaps", {"apiVersion": "v1", "kind": "ConfigMap",
                                "metadata": {"name": "checkout-code", "labels": _PART}, "data": {"server.py": SERVER}}),
        (f"{core}/services", {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "checkout", "labels": _PART},
                              "spec": {"selector": {"app": "checkout"},
                                       "ports": [{"name": "http", "port": 80, "targetPort": 8080}]}}),
        (f"{apps}/deployments", _deployment("checkout", checkout, ours_to_choose)),
        (f"{apps}/deployments", _deployment("shopper", shopper, ours_to_choose)),
    ]


def _why(status: int, data: bytes) -> str:
    try:
        return f"{status}: {json.loads(data).get('message', '')}"
    except ValueError:
        return str(status)


def _ours(api) -> tuple[bool | None, str]:
    """(whether the practice namespace carries Sniffdog's mark, why not): None when it can't be read."""
    status, data = kube.request(api, "GET", f"/api/v1/namespaces/{NAMESPACE}")
    if status == 404:
        return None, "there is no practice incident"
    if status != 200:
        return None, f"couldn't read namespace {NAMESPACE} ({_why(status, data)})"
    try:
        meta = json.loads(data or b"{}").get("metadata") or {}
    except ValueError:
        return None, f"couldn't read namespace {NAMESPACE}"
    if (meta.get("annotations") or {}).get(MARK) != "true":
        return False, f"namespace {NAMESPACE} is not one Sniffdog made for practice, so it was left alone"
    if meta.get("deletionTimestamp"):
        return None, f"the last practice incident is still being removed (namespace {NAMESPACE}); try again in a minute"
    return True, ""


def _refused(api) -> str:
    """Why the pods of the practice can't be made or started here, or "". A Deployment is let in by many a cluster that then
    refuses its pods, and only the Deployment's own status says so."""
    until = time.time() + 20
    while time.time() < until:
        SLEEP(1)
        status, data = kube.request(api, "GET", f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments")
        found = (json.loads(data or b"{}").get("items") or []) if status == 200 else []
        for d in found:
            for c in (d.get("status") or {}).get("conditions") or []:
                if c.get("type") == "ReplicaFailure" and c.get("status") == "True":
                    return str(c.get("message") or "its pods are refused")
        status, data = kube.request(api, "GET", f"/api/v1/namespaces/{NAMESPACE}/pods")
        pods = (json.loads(data or b"{}").get("items") or []) if status == 200 else []
        waiting = [(c.get("state") or {}).get("waiting") or {} for p in pods for c in (p.get("status") or {}).get("containerStatuses") or []]
        if any(w.get("reason") in ("ErrImagePull", "ImagePullBackOff", "InvalidImageName") for w in waiting):
            return f"the image {IMAGE} can't be pulled. Set SNIFFDOG_PRACTICE_IMAGE to a copy of it in your own registry"
        if len(pods) >= 2 and all((p.get("status") or {}).get("phase") == "Running" for p in pods):
            return ""
    return ""  # still pulling, most likely: then the incident itself shows


def start(api=None) -> dict:
    """Create the practice incident (again is fine: what exists is left as it is). Where it can't run, nothing of it stays."""
    api = api or kube.api_client()
    new, owner = True, []
    # a cluster that gives every namespace users of its own refuses pods that name one
    ours_to_choose = kube.request(api, "GET", "/apis/security.openshift.io/v1")[0] != 200

    def give_up(why: str) -> dict:
        if new:
            kube.request(api, "DELETE", f"/api/v1/namespaces/{NAMESPACE}")
        return {"error": f"The practice incident can't run in this cluster: {' '.join(why.split())[:400]}. "
                         + ("Nothing of it is left. " if new else "") + ELSEWHERE}

    for path, body in [*around(), *objects(ours_to_choose=ours_to_choose)]:
        if owner and body["kind"] in ("ConfigMap", "Service", "Deployment"):
            body["metadata"]["ownerReferences"] = owner  # so that they end with the clock
        status, data = kube.request(api, "POST", path, body=body)
        if status == 409 and body["kind"] == "Namespace":  # there already: only fill it if Sniffdog made it
            ours, why = _ours(api)
            if not ours:
                return {"error": why}
            new = False
            continue
        if status not in (200, 201, 202, 409):
            if body["kind"] == "Namespace":
                return {"error": f"couldn't create the Namespace {NAMESPACE} ({_why(status, data)}). The practice needs one of its own. "
                                 + ELSEWHERE}
            return give_up(f"the {body['kind']} {body['metadata']['name']} was refused ({_why(status, data)})")
        if body["kind"] == "Job":
            if status == 409:
                status, data = kube.request(api, "GET", f"{path}/{body['metadata']['name']}")
            made = json.loads(data or b"{}").get("metadata") or {}
            if made.get("uid"):
                from backend.harness.executors import owned_by_timer

                owner = owned_by_timer({"name": body["metadata"]["name"], "uid": made["uid"]})
    if why := _refused(api):
        return give_up(why)
    return {"namespace": NAMESPACE, "set_up": "checkout (1 pod, a 260 MB cache in a 320Mi limit) behind a Service, and "
            "a caller sending it steady traffic. It needs about a minute to start and show memory readings.",
            "ask": ASK, "remove_with": "practice stop", "ends": f"its pods end by themselves after {HOURS} hours"}


def stop(api=None) -> dict:
    """Remove the practice namespace, and only if Sniffdog marked it as its own."""
    api = api or kube.api_client()
    ours, why = _ours(api)
    if ours is None and why.startswith("there is no"):
        return {"removed": None, "note": "there is no practice incident to remove"}
    if not ours:
        return {"error": why}
    status, data = kube.request(api, "DELETE", f"/api/v1/namespaces/{NAMESPACE}")
    if status not in (200, 202):
        return {"error": f"couldn't remove namespace {NAMESPACE} ({_why(status, data)})"}
    return {"removed": NAMESPACE, "note": "Kubernetes takes some seconds to finish that"}
