"""A practice incident: something real to investigate, fix and prove, in its own namespace."""

import asyncio
import json

from sniffdog import practice


class FakeCluster:
    """Stands in for kube.request: records each call and answers like the API server."""

    def __init__(self, existing=(), namespace_annotations=None, refuse=None):
        self.calls, self.existing, self.refuse = [], set(existing), refuse
        self.annotations = namespace_annotations

    def __call__(self, api, method, path, *, params=None, body=None, timeout=None):
        self.calls.append((method, path, body))
        if self.refuse and self.refuse in path:
            return 403, b'{"message": "namespaces is forbidden: User cannot create resource"}'
        if method == "GET":
            if self.annotations is None:
                return 404, b"{}"
            return 200, json.dumps({"metadata": {"annotations": self.annotations}}).encode()
        if method == "POST" and path in self.existing:
            return 409, b"{}"
        return (200 if method == "DELETE" else 201), b"{}"


def test_start_creates_the_incident_in_its_own_namespace(monkeypatch):
    fake = FakeCluster()
    monkeypatch.setattr(practice.kube, "request", fake)
    r = practice.start(api=object())
    posts = [(p, b["kind"]) for m, p, b in fake.calls if m == "POST"]
    assert posts[0] == ("/api/v1/namespaces", "Namespace")
    kinds = [k for _, k in posts]
    assert kinds == ["Namespace", "ConfigMap", "Deployment", "Service", "Deployment"]
    assert all(p.startswith(f"/api/v1/namespaces/{practice.NAMESPACE}/") or p.startswith(
        f"/apis/apps/v1/namespaces/{practice.NAMESPACE}/") for p, _ in posts[1:])
    checkout = next(b for m, p, b in fake.calls if m == "POST" and b["metadata"]["name"] == "checkout"
                    and b["kind"] == "Deployment")
    app = checkout["spec"]["template"]["spec"]["containers"][0]
    assert {"name": "CACHE_MB", "value": str(practice.CACHE_MB)} in app["env"]
    assert app["resources"]["limits"]["memory"] == practice.LIMIT
    assert r["namespace"] == practice.NAMESPACE and "sniffdog-practice" in r["ask"]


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
