"""A practice incident: something real to investigate, fix and prove, when nothing is broken.

It is created in its own namespace, `sniffdog-practice`: a checkout service whose response cache is sized too large
for its pod, so it sits at about 90% of its memory limit, and a caller that sends it steady traffic. The real fix is a
smaller cache (CACHE_MB). Raising the limit only moves the metric by itself, and a restart changes nothing, which
the verdict says. Nothing outside the namespace is touched, and `stop` removes only a namespace Sniffdog marked as
its own.
"""

from __future__ import annotations

import json

from backend.harness import kube

NAMESPACE = "sniffdog-practice"
MARK = "sniffdog.dev/practice"
CACHE_MB = 260  # with Python and a 16 MB response, about 90% of LIMIT: sized for a laptop's kind cluster
LIMIT = "320Mi"
ASK = (f"checkout in namespace {NAMESPACE} sits at about 90% of its memory limit; find out why and fix it "
       "(it's a practice incident)")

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

_PART = {"app.kubernetes.io/part-of": NAMESPACE}


def _deployment(name: str, container: dict) -> dict:
    labels = {"app": name, **_PART}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "labels": labels},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": labels}, "spec": {"containers": [container], **(
                         {"volumes": [{"name": "code", "configMap": {"name": "checkout-code"}}]}
                         if name == "checkout" else {})}}}}


def objects(ns: str = NAMESPACE) -> list[tuple[str, dict]]:
    """(API path to POST to, object), in the order they are created."""
    core, apps = f"/api/v1/namespaces/{ns}", f"/apis/apps/v1/namespaces/{ns}"
    checkout = {"name": "app", "image": "python:3.12-alpine", "command": ["python", "-u", "/code/server.py"],
                "env": [{"name": "CACHE_MB", "value": str(CACHE_MB)}],
                "ports": [{"name": "http", "containerPort": 8080}],
                "resources": {"requests": {"memory": "96Mi", "cpu": "50m"}, "limits": {"memory": LIMIT}},
                "volumeMounts": [{"name": "code", "mountPath": "/code"}]}
    shopper = {"name": "caller", "image": "busybox:1.36",
               "command": ["sh", "-c", "while true; do wget -q -T 2 -O /dev/null http://checkout/ ; sleep 0.2; done"],
               "resources": {"requests": {"memory": "8Mi", "cpu": "10m"}}}
    return [
        ("/api/v1/namespaces", {"apiVersion": "v1", "kind": "Namespace", "metadata": {
            "name": ns, "labels": _PART, "annotations": {MARK: "true"}}}),
        (f"{core}/configmaps", {"apiVersion": "v1", "kind": "ConfigMap",
                                "metadata": {"name": "checkout-code", "labels": _PART}, "data": {"server.py": SERVER}}),
        (f"{apps}/deployments", _deployment("checkout", checkout)),
        (f"{core}/services", {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "checkout", "labels": _PART},
                              "spec": {"selector": {"app": "checkout"},
                                       "ports": [{"name": "http", "port": 80, "targetPort": 8080}]}}),
        (f"{apps}/deployments", _deployment("shopper", shopper)),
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
        annotations = (json.loads(data or b"{}").get("metadata") or {}).get("annotations") or {}
    except ValueError:
        return None, f"couldn't read namespace {NAMESPACE}"
    if annotations.get(MARK) != "true":
        return False, f"namespace {NAMESPACE} is not one Sniffdog made for practice, so it was left alone"
    return True, ""


def start(api=None) -> dict:
    """Create the practice incident (again is fine: what exists is left as it is)."""
    api = api or kube.api_client()
    for path, body in objects():
        status, data = kube.request(api, "POST", path, body=body)
        if status == 409 and body["kind"] == "Namespace":  # there already: only fill it if Sniffdog made it
            ours, why = _ours(api)
            if not ours:
                return {"error": why}
            continue
        if status not in (200, 201, 202, 409):
            return {"error": f"couldn't create the {body['kind']} {body['metadata']['name']} ({_why(status, data)}). "
                             "The practice needs to create a namespace and deployments in this cluster."}
    return {"namespace": NAMESPACE, "set_up": "checkout (1 pod, a 260 MB cache in a 320Mi limit) behind a Service, and "
            "a caller sending it steady traffic. It needs about a minute to start and show memory readings.",
            "ask": ASK, "remove_with": "practice stop"}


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
    return {"removed": NAMESPACE}
