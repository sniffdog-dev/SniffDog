"""The practice incident on a real control plane: python tests/control_plane/check_practice.py [Kubernetes version]

Needs Linux, openssl and the internet. The API server, the controllers and what they admit, own and remove are real; the machines
are stand-ins (see plane.py), so no image is pulled and no container runs."""

from __future__ import annotations

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

from check_sandbox import WRONG, check, part  # noqa: E402
from plane import Api, Nodes, Plane, World, until  # noqa: E402

from sniffdog import practice  # noqa: E402

NS = f"/api/v1/namespaces/{practice.NAMESPACE}"
APPS = f"/apis/apps/v1/namespaces/{practice.NAMESPACE}"


def main():
    version = (sys.argv[1:] + ["v1.38.0"])[0]
    plane = Plane(version, {"root": ("root", "system:masters"), "sam": ("sam", "")}, port=16443, flags=["--allow-privileged=true"])
    api = Api(plane.client("root"))
    assert until(lambda: api("GET", "/api/v1/namespaces/default"), 60), "the API server did not start"
    nodes = Nodes(plane, api, World(), count=3)
    nodes.start()
    print(f"Kubernetes {version}", flush=True)
    root = plane.client("root")

    def there():
        return sorted(f"{k}/{x['metadata']['name']}" for k, g in (("pods", NS), ("services", NS), ("deployments", APPS), ("replicasets", APPS), (
            "jobs", f"/apis/batch/v1/namespaces/{practice.NAMESPACE}")) for x in api("GET", f"{g}/{k}")["items"])

    def runs():
        """1. it runs where only the strictest pods may"""
        t, said = time.time(), practice.start(root)
        check(f"started in {time.time() - t:.0f} s", said.get("namespace") == practice.NAMESPACE, said)
        level = api("GET", NS)["metadata"]["labels"].get("pod-security.kubernetes.io/enforce")
        check("its namespace lets only the strictest in, and its pods are there", level == "restricted" and sum(x.startswith("pods/") for x in there()) == 2, there())
        api("PATCH", f"{APPS}/deployments/checkout", {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [
            {"name": "CACHE_MB", "value": "32"}]}]}}}}, "application/strategic-merge-patch+json")
        check("the fix rolls out", until(lambda: (api("GET", f"{APPS}/deployments/checkout").get("status") or {}).get("updatedReplicas") == 1, 30))
        check("starting it again is fine", practice.start(root).get("namespace") == practice.NAMESPACE)

    def ends():
        """2. nobody comes back"""
        t = time.time()
        api("PATCH", f"/apis/batch/v1/namespaces/{practice.NAMESPACE}/jobs/practice-clock", {"spec": {"activeDeadlineSeconds": 3}}, "application/merge-patch+json")
        gone = until(lambda: not there(), 60, 1)
        check(f"when its time is up the cluster removes it itself ({time.time() - t:.0f} s)", bool(gone), there())
        check("and it can be started again in what is left", practice.start(root).get("namespace") == practice.NAMESPACE and len(there()) >= 5, there())
        check("stopped", practice.stop(root).get("removed") == practice.NAMESPACE)
        said = practice.start(root)
        check("starting while that goes on says so, or works", "still being removed" in str(said.get("error")) or "namespace" in said, said)
        practice.stop(root)
        until(lambda: api.get(NS) is None, 60)

    def rules():
        """3. a company's own rules"""
        reg = "/apis/admissionregistration.k8s.io/v1"
        api("POST", f"{reg}/validatingadmissionpolicies", {"metadata": {"name": "corp"}, "spec": {"failurePolicy": "Fail", "matchConstraints": {
            "resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]}, "validations": [{
                "expression": "object.spec.containers.all(c, c.image.startsWith('registry.corp/'))", "message": "images only from registry.corp"}]}})
        api("POST", f"{reg}/validatingadmissionpolicybindings", {"metadata": {"name": "corp"}, "spec": {"policyName": "corp", "validationActions": ["Deny"]}})
        time.sleep(8)
        said = practice.start(root)
        check("the reason is said, and what to do instead", "images only from registry.corp" in said.get("error", "") and "sniffdog demo" in said["error"], said)
        check("nothing of it is left", bool(until(lambda: api.get(NS) is None, 60)))
        said = practice.start(plane.client("sam"))
        check("who may not make a namespace is told so", "couldn't create the Namespace" in said.get("error", ""), said)

    for fn in (runs, ends, rules):
        part(fn)
    nodes.going = False
    print("\n" + (f"{len(WRONG)} WRONG: {WRONG}" if WRONG else "all as it should be"), flush=True)
    plane.stop()
    return len(WRONG)


if __name__ == "__main__":
    sys.exit(main())
