"""A practice incident: something real to investigate, fix and prove, in its own namespace."""

import asyncio
import json

from sniffdog import practice


class FakeCluster:
    """Stands in for kube.request: records each call and answers like the API server."""

    def __init__(self, existing=(), namespace_annotations=None, refuse=None):
        self.calls, self.existing, self.refuse = [], set(existing), refuse
        self.annotations = namespace_annotations
        self.openshift, self.deployments = False, []
        self.pods = [{"status": {"phase": "Running"}}] * 2

    def __call__(self, api, method, path, *, params=None, body=None, timeout=None):
        self.calls.append((method, path, body))
        if self.refuse and method != "GET" and self.refuse in path:
            return 403, b'{"message": "namespaces is forbidden: User cannot create resource"}'
        if method == "GET" and path == "/apis/security.openshift.io/v1":
            return (200 if self.openshift else 404), b"{}"
        if method == "GET" and path.endswith(("/deployments", "/pods")):
            return 200, json.dumps({"items": self.deployments if path.endswith("/deployments") else self.pods}).encode()
        if method == "GET":
            if self.annotations is None:
                return 404, b"{}"
            return 200, json.dumps({"metadata": {"annotations": self.annotations}}).encode()
        if method == "POST" and path in self.existing:
            return 409, b"{}"
        return (200, b"{}") if method == "DELETE" else (201, json.dumps({"metadata": {"uid": "u-1"}}).encode())


def test_start_creates_the_incident_in_its_own_namespace(monkeypatch):
    fake = FakeCluster()
    monkeypatch.setattr(practice.kube, "request", fake)
    r = practice.start(api=object())
    posts = [(p, b["kind"]) for m, p, b in fake.calls if m == "POST"]
    assert posts[0] == ("/api/v1/namespaces", "Namespace")
    kinds = [k for _, k in posts]
    # the walls, the limits and the clock are there before anything runs, and the Service before its caller, who knows it by address
    assert kinds == ["Namespace", "NetworkPolicy", "ResourceQuota", "LimitRange", "Job", "ConfigMap", "Service", "Deployment", "Deployment"]
    assert all(f"/namespaces/{practice.NAMESPACE}/" in p for p, _ in posts[1:])
    checkout = next(b for m, p, b in fake.calls if m == "POST" and b["metadata"]["name"] == "checkout"
                    and b["kind"] == "Deployment")
    app = checkout["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "CACHE_MB", "value": str(practice.CACHE_MB)} in app["env"]
    assert app["resources"]["limits"]["memory"] == practice.LIMIT
    assert r["namespace"] == practice.NAMESPACE and "sniffdog-practice" in r["ask"]


def made(fake, kind):
    return [b for m, _, b in fake.calls if m == "POST" and b["kind"] == kind]


def test_it_is_small_walled_and_ends_by_itself(monkeypatch):
    fake = FakeCluster()
    monkeypatch.setattr(practice.kube, "request", fake)
    assert "4 hours" in practice.start(api=object())["ends"]
    assert made(fake, "Namespace")[0]["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    wall = made(fake, "NetworkPolicy")[0]["spec"]
    assert wall["podSelector"] == {} and wall["egress"] == [{"to": [{"podSelector": {}}]}] and set(wall["policyTypes"]) == {"Ingress", "Egress"}
    clock = made(fake, "Job")[0]["spec"]
    assert (clock["parallelism"], clock["activeDeadlineSeconds"], clock["ttlSecondsAfterFinished"]) == (0, 4 * 3600, 0)
    from backend.harness import kinds
    for body in made(fake, "Deployment") + made(fake, "Service") + made(fake, "ConfigMap"):
        assert body["metadata"]["ownerReferences"][0]["uid"] == "u-1" and kinds.owner(body) is None  # it goes with the clock, and a fix may change it
    for d in made(fake, "Deployment"):
        pod = d["spec"]["template"]["spec"]
        box = pod["containers"][0]
        assert pod["securityContext"] == {"runAsNonRoot": True, "runAsUser": 65534, "seccompProfile": {"type": "RuntimeDefault"}}
        assert box["securityContext"]["capabilities"] == {"drop": ["ALL"]} and box["resources"]["limits"]["memory"] and pod["automountServiceAccountToken"] is False
        assert box["image"].startswith("public.ecr.aws/docker/library/")  # Docker Hub counts pulls, and refuses after some


def test_where_every_namespace_has_users_of_its_own_no_user_is_named(monkeypatch):
    fake = FakeCluster()
    fake.openshift = True
    monkeypatch.setattr(practice.kube, "request", fake)
    practice.start(api=object())
    assert all("runAsUser" not in d["spec"]["template"]["spec"]["securityContext"] for d in made(fake, "Deployment"))


def test_where_its_pods_may_not_run_the_reason_is_said_and_nothing_stays(monkeypatch):
    fake = FakeCluster()
    fake.pods, fake.deployments = [], [{"status": {"conditions": [{"type": "ReplicaFailure", "status": "True", "message":
                                       'admission webhook "validate.kyverno.svc-fail" denied the request: images only from registry.corp'}]}}]
    monkeypatch.setattr(practice.kube, "request", fake)
    monkeypatch.setattr(practice, "SLEEP", lambda s: None)
    r = practice.start(api=object())
    assert "images only from registry.corp" in r["error"] and "Nothing of it is left" in r["error"] and "sniffdog demo" in r["error"]
    assert ("DELETE", f"/api/v1/namespaces/{practice.NAMESPACE}", None) in fake.calls
    # the same in a namespace that was there already: what is in it stays
    fake = FakeCluster(existing={"/api/v1/namespaces"}, namespace_annotations={practice.MARK: "true"}, refuse="/deployments")
    monkeypatch.setattr(practice.kube, "request", fake)
    assert "Deployment checkout was refused" in practice.start(api=object())["error"] and not any(m == "DELETE" for m, _, _ in fake.calls)


def test_an_image_that_cannot_be_pulled_is_said_with_the_way_around_it(monkeypatch):
    fake = FakeCluster()
    fake.pods = [{"status": {"phase": "Pending", "containerStatuses": [{"state": {"waiting": {"reason": "ErrImagePull"}}}]}}]
    monkeypatch.setattr(practice.kube, "request", fake)
    monkeypatch.setattr(practice, "SLEEP", lambda s: None)
    assert "SNIFFDOG_PRACTICE_IMAGE" in practice.start(api=object())["error"]


def test_the_caller_reaches_the_service_without_dns():
    """Its real program, against a real server: it gets the address from its environment, as Kubernetes sets it."""
    import os
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, HTTPServer

    asked = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), H)
    caller = subprocess.Popen([sys.executable, "-c", practice.CALLER], env={
        **os.environ, "CHECKOUT_SERVICE_HOST": "127.0.0.1", "CHECKOUT_SERVICE_PORT": str(server.server_port)})
    try:
        server.timeout = 20
        for _ in range(3):
            server.handle_request()
    finally:
        caller.kill()
        server.server_close()
    assert asked == ["/", "/", "/"]


def test_starting_again_while_the_last_one_is_going_says_so(monkeypatch):
    fake = FakeCluster(existing={"/api/v1/namespaces"}, namespace_annotations={practice.MARK: "true"})
    real = fake.__call__

    def going(api, method, path, **kw):
        status, data = real(api, method, path, **kw)
        if method == "GET" and path == f"/api/v1/namespaces/{practice.NAMESPACE}":
            data = json.dumps({"metadata": {"annotations": {practice.MARK: "true"}, "deletionTimestamp": "x"}}).encode()
        return status, data

    monkeypatch.setattr(practice.kube, "request", going)
    assert "still being removed" in practice.start(api=object())["error"]


def test_starting_again_is_fine_and_a_refusal_is_said_plainly(monkeypatch):
    monkeypatch.setattr(practice.kube, "request", FakeCluster(existing={"/api/v1/namespaces"},
                                                              namespace_annotations={practice.MARK: "true"}))
    assert practice.start(api=object())["namespace"] == practice.NAMESPACE  # already there from an earlier run
    monkeypatch.setattr(practice.kube, "request", FakeCluster(refuse="/api/v1/namespaces"))
    r = practice.start(api=object())
    assert "error" in r and "403" in r["error"] and "forbidden" in r["error"]


def test_stop_removes_only_a_namespace_that_sniffdog_made_for_practice(monkeypatch):
    ours = FakeCluster(namespace_annotations={practice.MARK: "true"})
    monkeypatch.setattr(practice.kube, "request", ours)
    assert practice.stop(api=object())["removed"] == practice.NAMESPACE
    assert ("DELETE", f"/api/v1/namespaces/{practice.NAMESPACE}", None) in ours.calls
    theirs = FakeCluster(namespace_annotations={})  # a namespace of the same name that someone else made
    monkeypatch.setattr(practice.kube, "request", theirs)
    assert "not one Sniffdog made" in practice.stop(api=object())["error"]
    assert not any(m == "DELETE" for m, _, _ in theirs.calls)


def test_the_agent_sets_up_practice_only_after_the_person_approves(monkeypatch, tmp_path):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from sniffdog.agent import Session, build_agent, turn

    from .test_agent import Policy, call, fake_cluster, tool_results

    fake = FakeCluster()
    monkeypatch.setattr(practice.kube, "request", fake)
    monkeypatch.setattr(practice.kube, "api_client", lambda *a, **k: object())

    def decide(messages):
        res = tool_results(messages)
        if "practice" not in res:
            return call("practice", action="start")
        return AIMessage(content=res["practice"][:200])

    asked = []

    async def reject(req):
        asked.append(req)
        return {"type": "reject", "message": "not now"}

    from sniffdog.backends import LocalBackend

    backend = LocalBackend(str(tmp_path / "m.sqlite3"), str(tmp_path / "c.sqlite3"), handle="alice")
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    asyncio.run(turn(agent, "t1", "how does this work? nothing is broken", approve=reject,
                     on_message=lambda m: None, on_tool=lambda n, a: None))
    assert [r["name"] for r in asked] == ["practice"]
    assert "sniffdog-practice" in asked[0]["description"] and "Nothing else" in asked[0]["description"]
    assert fake.calls == []  # rejected: nothing was created


def test_start_never_fills_a_namespace_someone_else_made(monkeypatch):
    """Seen in review: an existing sniffdog-practice without Sniffdog's mark was filled anyway."""
    fake = FakeCluster(existing={"/api/v1/namespaces"}, namespace_annotations={})
    monkeypatch.setattr(practice.kube, "request", fake)
    r = practice.start(api=object())
    assert "not one Sniffdog made" in r["error"]
    assert [m for m, p, _ in fake.calls if m == "POST"] == ["POST"]  # only the namespace was tried


def test_stop_says_plainly_when_it_cannot_read_the_namespace(monkeypatch):
    class Refusing(FakeCluster):
        def __call__(self, api, method, path, **kw):
            self.calls.append((method, path, kw.get("body")))
            return 403, b"forbidden, not json"

    fake = Refusing()
    monkeypatch.setattr(practice.kube, "request", fake)
    r = practice.stop(api=object())
    assert "403" in r["error"] and not any(m == "DELETE" for m, _, _ in fake.calls)
