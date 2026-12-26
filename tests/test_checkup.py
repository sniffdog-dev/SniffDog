"""Reading a whole cluster, and what is said when parts of it can't be read."""

import json
import threading
from types import SimpleNamespace

import pytest

from sniffdog_check import checkup, cli, cluster, mcp, prometheus
from sniffdog_check.checks.base import AREAS, RESOURCES, Finding, Report


@pytest.fixture
def server(monkeypatch):
    """An API server: path -> items, a status, text, or a list of pages."""
    answers, asked, lock = {}, [], threading.Lock()

    def get(api, path, params=None, timeout=0, headers=None):
        with lock:
            asked.append(path)
        a = answers.get(path, [])
        if isinstance(a, Exception):
            raise a
        if isinstance(a, int):
            return a, json.dumps({"message": "no"}).encode(), {}
        if isinstance(a, str):
            return 200, a.encode(), {}
        if isinstance(a, dict):
            return 200, json.dumps(a).encode(), {}
        if a and isinstance(a[0], list):
            n = int(dict(params or []).get("continue") or 0)
            more = {"continue": str(n + 1)} if n + 1 < len(a) else {}
            return 200, json.dumps({"metadata": more, "items": a[n]}).encode(), {}
        return 200, json.dumps({"metadata": {}, "items": a}).encode(), {}

    monkeypatch.setattr(cluster, "get", get)
    return SimpleNamespace(answers=answers, asked=asked)


def pod(name, **kw):
    return {"metadata": {"name": name, "namespace": "shop", "managedFields": [{"big": 1}], **kw}}


def test_every_page_is_read_and_no_secret_is_asked_for(server):
    server.answers |= {"/api/v1/pods": [[pod("a")], [pod("b")]], "/version": {"gitVersion": "v1.33.2"}}
    s = checkup.snapshot(None, now=5.0)
    assert [p["metadata"]["name"] for p in s.get("pods")] == ["a", "b"] and s.version == "v1.33.2"
    assert "managedFields" not in s.get("pods")[0]["metadata"]
    assert set(s.objects) == set(RESOURCES) and s.missing == {}
    assert not any("secret" in path for path in server.asked)


def test_what_cannot_be_read_is_said(server):
    server.answers |= {"/api/v1/nodes": 403, "/api/v1/services": TimeoutError("slow"), "/api/v1/events": 500, RESOURCES["certificates"][0]: 404}
    s = checkup.snapshot(None)
    assert s.missing == {"nodes": "no permission", "services": "no answer in time", "events": "the API server said 500"}
    assert s.objects["certificates"] == [] and "pods" in s.objects


def test_half_a_list_is_not_a_list(server, monkeypatch):
    calls, whole = [], cluster.get

    def get(api, path, params=None, timeout=0, headers=None):
        if path == "/api/v1/pods":
            calls.append(1)
            if len(calls) == 2:
                return 410, b'{"message": "expired"}', {}
            return 200, json.dumps({"metadata": {"continue": "x"}, "items": [pod("a")]}).encode(), {}
        return whole(api, path, params)

    monkeypatch.setattr(cluster, "get", get)
    s = checkup.snapshot(None)
    assert "pods" not in s.objects and "pods" in s.missing


def test_an_account_with_one_namespace_gets_that_one(server):
    server.answers |= {"/api/v1/pods": 403, "/api/v1/namespaces/shop/pods": [pod("a")]}
    s = checkup.snapshot(None, names=["shop"])
    assert len(s.get("pods")) == 1 and "pods" in s.partial


def test_a_cluster_that_is_gone_is_noticed_at_once(server):
    server.answers["/version"] = ConnectionError("refused")
    with pytest.raises(ConnectionError):
        checkup.snapshot(None)
    assert server.asked == ["/version"]


def test_an_empty_cluster_can_be_checked(server):
    report = checkup.check(None)
    assert sum(report.checked.values()) > 50 and not [n for n in report.not_checked if "the check failed" in n["why"]]


def test_one_namespace_keeps_its_own_findings_and_the_clusters():
    def f(*ns):
        return Finding("x", "dns", "broken", "r", "t", "c", "n", namespaces=list(ns))

    got = checkup.only_for(Report([f("shop"), f("other"), f("kube-system"), f()], {}, []), ["shop"]).findings
    assert [x.namespaces for x in got] == [["shop"], ["kube-system"], []]


# ── what a person sees ──


def _report(severity="broken", **kw):
    return {"findings": [Finding("dns_pods_down", "dns", severity, "kube-system/deployment/coredns", "Cluster DNS is down", "Both pods were OOMKilled.",
                                 "Raise the limit.", "kubectl -n kube-system get pods", ["OOMKilled twice"], **kw).to_dict()],
            "checked": {"dns": 4}, "not_checked": [{"check": "pvc_pending", "area": "storage", "why": "pods: no permission"}]}


def test_it_says_what_is_wrong_why_and_what_to_do():
    out = cli.render(_report(), "dev")
    for words in ("BROKEN  Cluster DNS is down", "Both pods were OOMKilled.", "Raise the limit.", "$ kubectl -n kube-system get pods", "Not checked: 1 check (Storage)"):
        assert words in out
    assert "OOMKilled twice" not in out and "\033" not in out
    assert "OOMKilled twice" in cli.render(_report(), "dev", True) and "pvc_pending: pods: no permission" in cli.render(_report(), "dev", True)


def test_a_notice_waits_for_all():
    out = cli.render(_report("notice"), "dev")
    assert "Cluster DNS" not in out and "1 more notice: sniffdog-check --all" in out


def test_nothing_found_is_not_said_of_what_was_not_read():
    empty = {"findings": [], "checked": {"dns": 4}, "not_checked": []}
    assert "Nothing wrong was found.\n" in cli.render(empty, "dev")
    assert "in what could be read" in cli.render({**empty, "not_checked": _report()["not_checked"]}, "dev")
    assert "Nothing could be checked." in cli.render({**empty, "checked": {}}, "dev")


@pytest.mark.parametrize("severity, fail_on, code", [("broken", "broken", 1), ("at_risk", "broken", 0), ("at_risk", "at_risk", 1), ("broken", "never", 0)])
def test_the_exit_code(monkeypatch, capsys, severity, fail_on, code):
    monkeypatch.setattr(cluster, "connect", lambda context: None)
    monkeypatch.setattr(prometheus, "find", lambda api, url=None: None)
    monkeypatch.setattr(checkup, "check", lambda *a, **k: SimpleNamespace(to_dict=lambda: _report(severity)))
    assert cli.main(["--json", "--fail-on", fail_on]) == code
    assert json.loads(capsys.readouterr().out)["checked"] == {"dns": 4}


def test_no_cluster_is_told_in_words(monkeypatch, capsys):
    def refuse(context):
        raise ConnectionError("refused")

    monkeypatch.setattr(cluster, "connect", refuse)
    assert cli.main([]) == 2 and "Can't reach the cluster." in capsys.readouterr().err


# ── what an agent gets ──


def test_an_agent_hears_first_what_is_unknown():
    got = mcp.answer(_report())
    assert list(got)[:2] == ["checked", "not_checked"] and got["not_checked"] == {"Storage": ["pods: no permission"]}
    assert "covers" not in got["findings"][0] and got["more_findings"] == 0


def test_a_long_answer_is_cut_between_findings():
    r = _report()
    r["findings"] *= 50
    got = mcp.answer(r, 4000)
    assert len(json.dumps(got)) <= 4000 and got["more_findings"] == 50 - len(got["findings"]) > 0


# ── Prometheus ──


def test_the_likeliest_prometheus_is_asked(server):
    def service(name, **labels):
        return {"metadata": {"namespace": "monitoring", "name": name, "labels": labels}, "spec": {"clusterIP": "10.0.0.1", "ports": [{"name": "web", "port": 9090}]}}

    server.answers["/api/v1/services"] = [service("prometheus-operator"), service("alertmanager"), service("prom", app="prometheus"), service("web")]
    base = "/api/v1/namespaces/monitoring/services/prom:9090/proxy/api/v1/query"
    server.answers[base] = {"data": {"result": [{"metric": {}, "value": [0, "1"]}]}}
    found = prometheus.find(None)
    assert found.where == "monitoring/prom" and found.query("up")[0]["value"][1] == "1"


def test_no_prometheus_is_no_problem(server):
    server.answers["/api/v1/services"] = 403
    assert prometheus.find(None) is None


# ── the promise ──


def test_only_one_place_sends_requests_to_the_cluster_and_it_only_gets():
    import pathlib
    import re

    for path in pathlib.Path(checkup.__file__).parent.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"""\.request\(\s*["'](?!GET)""", text), path
        assert not re.search(r"\b(?:CoreV1Api|AppsV1Api|call_api|subprocess|os\.system)\b", text), path
        assert ".request(" not in text or path.name in ("cluster.py", "prometheus.py"), path


def test_every_area_has_checks():
    from sniffdog_check.checks.base import all_checks

    assert {c.area for c in all_checks().values()} == set(AREAS)
