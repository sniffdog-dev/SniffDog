"""The screens a person meets first, run for real: nothing between the command and a pretend cluster is replaced."""

import io
import json
import re
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sniffdog import cli, connect, hello, kit
from sniffdog.ui import make_console

from .test_adaptive_memory import memory  # noqa: F401  (a fixture)
from .test_held import Prom, shipped  # noqa: F401  (a fixture)

ROOT = Path(__file__).resolve().parent.parent


def iso(seconds_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))


def dying(name):
    """A service whose only pod keeps running out of memory: its pod, its ReplicaSet and its Deployment."""
    spec = {"containers": [{"name": "app", "image": f"{name}:1", "resources": {"limits": {"memory": "256Mi"}}}], "nodeName": "n1"}
    def meta(n, owner=None, **kw):
        return {"name": n, "namespace": "shop", "creationTimestamp": iso(9000), "labels": {"app": name}, **kw,
                **({"ownerReferences": [{"kind": owner[0], "name": owner[1], "controller": True}]} if owner else {})}
    pod = {"metadata": meta(f"{name}-a-1", ("ReplicaSet", f"{name}-a")), "spec": spec, "status": {"phase": "Running", "containerStatuses": [{
        "name": "app", "ready": False, "restartCount": 5, "state": {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off"}},
        "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137, "startedAt": iso(400), "finishedAt": iso(300)}}}]}}
    replicas = {"metadata": meta(f"{name}-a", ("Deployment", name), annotations={"deployment.kubernetes.io/revision": "1"}), "spec": {}, "status": {}}
    deployment = {"metadata": meta(name), "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}}, "template": {"spec": spec}}, "status": {}}
    return pod, replicas, deployment


class Api:
    """What the API server answers: one service that keeps running out of memory, and otherwise nothing."""

    def __init__(self):
        self.has = {"list_namespace": [{"metadata": {"name": "shop"}}]}

    def dies(self, name):
        for kind, item in zip(("pod", "replica_set", "deployment"), dying(name)):
            self.has[f"list_{kind}_for_all_namespaces"] = self.has[f"list_namespaced_{kind}"] = [item]

    def __getattr__(self, name):
        if name.startswith("read_namespaced_pod_log"):
            return lambda *a, **k: "ready, cache 190 MB\n"
        if not name.startswith("list_"):
            raise AttributeError(name)
        return lambda *a, **k: {"items": self.has.get(name, [])}


@pytest.fixture()
def cluster(monkeypatch, shipped):  # noqa: F811
    prom = Prom(shipped)
    prom.label, prom.query, prom.range, prom.read = "pretend", lambda *a, **k: [], lambda *a, **k: [], lambda *a, **k: None
    api = prom.api = Api()
    api.dies("cart")

    def request(api_, method, path, *, params=None, body=None, timeout=None):
        assert method == "GET"  # looking changes nothing
        listed = {"/api/v1/pods": "pod", "/api/v1/events": "event", "/apis/apps/v1/replicasets": "replica_set",
                  "/apis/apps/v1/deployments": "deployment"}.get(path)
        said = getattr(api, f"list_{listed}_for_all_namespaces")() if listed else {"items": []}
        return 200, json.dumps({"gitVersion": "v1.33.2"} if path == "/version" else said, default=str).encode()
    monkeypatch.setattr("backend.harness.kube.request", request)
    monkeypatch.setattr("backend.harness.kube.server_time", lambda *a, **k: time.time())
    monkeypatch.setattr(kit, "_KUBES", {})
    monkeypatch.setattr(kit, "_METRICS", {})
    monkeypatch.setattr(kit, "KUBE_FACTORY", lambda context=None: kit.Kube(api, api, api, api, api, api, "prod", api))
    monkeypatch.setattr(kit, "METRICS_FACTORY", lambda k: prom)
    monkeypatch.setattr("backend.harness.kube.current_context", lambda *a: "prod")
    monkeypatch.setattr(connect, "apply_saved", lambda: None)
    return prom


def first_screen(monkeypatch):
    out = io.StringIO()
    con = make_console(file=out, width=140)
    monkeypatch.setattr(kit, "console", lambda: con)
    monkeypatch.setattr(connect, "ran_before", lambda: True)
    monkeypatch.setattr(cli, "warm_up", lambda: None)
    hello.run(read=lambda text: "q")
    said = out.getvalue()
    assert not re.search(r"cluster failed|itself could not be checked|not defined|[A-Z]\w+Error\b", said), said
    return said


def test_the_first_screen_names_the_crash_and_what_became_of_the_last_fix(cluster, monkeypatch):
    said = first_screen(monkeypatch)
    assert "shop/cart" in said and re.search("oom|memory", said, re.I) and re.search(r"shop/checkout\s+your fix held", said), said
    assert "your fix held" not in first_screen(monkeypatch)  # told once


def test_a_service_that_dies_again_after_its_fix_is_not_called_held(cluster, monkeypatch):
    cluster.api.dies("checkout")
    said = first_screen(monkeypatch)
    assert "shop/checkout" in said and "your fix held" not in said


def test_the_brief_says_the_same_in_words_and_as_data(cluster):
    words = CliRunner().invoke(cli.app, ["brief"], env={"COLUMNS": "200"})
    assert words.exit_code == 0 and "shop/cart" in words.output and re.search(r"fixes that shipped\s+✓ shop/checkout\s+held", words.output), words.output
    assert "could not be checked" not in words.output
    data = CliRunner().invoke(cli.app, ["brief", "--json"])
    b = json.loads(data.stdout)
    assert [f["state"] for f in b["fixes"]] == ["held"] and b["casualties"][0]["ref"] == "shop/cart"
    assert "NameError" not in json.dumps(b)


def test_no_code_uses_a_name_that_does_not_exist():
    """An import that was forgotten shows only when that line runs, which may be on a customer's screen."""
    checker, messages = pytest.importorskip("pyflakes.checker"), pytest.importorskip("pyflakes.messages")
    import ast

    files = [f for folder in ("sniffdog", "backend/harness") for f in (ROOT / folder).rglob("*.py")]
    if not files:
        pytest.skip("only the compiled program is here")
    found = []
    for f in files:
        for m in checker.Checker(ast.parse(f.read_text(encoding="utf-8")), str(f)).messages:
            if isinstance(m, messages.UndefinedName):
                found.append(f"{f.relative_to(ROOT)}:{m.lineno} {m.message_args[0]}")
    assert found == []
