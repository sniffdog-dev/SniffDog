"""Reading the whole cluster for the checks, and showing what they found (sniffdog/checkup.py)."""

import io
import json
import threading
from types import SimpleNamespace

import pytest
from rich.console import Console

from backend.harness import kube
from backend.harness.checks.base import RESOURCES, Finding, Report
from sniffdog import checkup
from sniffdog.ui import THEME


class Api:
    """An API server: path -> items, a status, or a list of pages."""

    def __init__(self, monkeypatch, answers=None, default=200):
        self.answers, self.asked, self.lock = answers or {}, [], threading.Lock()

        def request(api, method, path, *, params=None, body=None, timeout=None):
            with self.lock:
                self.asked.append((method, path, dict(params or [])))
            a = self.answers.get(path, [] if default == 200 else default)
            if isinstance(a, Exception):
                raise a
            if isinstance(a, int):
                return a, json.dumps({"message": "no"}).encode()
            if isinstance(a, str):
                return 200, a.encode()
            if isinstance(a, dict):
                return 200, json.dumps(a).encode()
            if a and isinstance(a[0], list):
                n = int(dict(params or []).get("continue") or 0)
                more = {"continue": str(n + 1)} if n + 1 < len(a) else {}
                return 200, json.dumps({"metadata": more, "items": a[n]}).encode()
            return 200, json.dumps({"metadata": {}, "items": a}).encode()

        monkeypatch.setattr(kube, "request", request)


CLIENTS = SimpleNamespace(api=object(), context="dev")


def pod(name, **kw):
    return {"metadata": {"name": name, "namespace": "shop", "managedFields": [{"big": 1}], **kw}}


def test_it_reads_everything_and_only_reads(monkeypatch):
    api = Api(monkeypatch, {"/api/v1/pods": [[pod("a")], [pod("b")]], "/version": {"gitVersion": "v1.33.2"}})
    s = checkup.snapshot(CLIENTS, now=5.0)
    assert [p["metadata"]["name"] for p in s.get("pods")] == ["a", "b"] and s.version == "v1.33.2" and s.now == 5.0
    assert "managedFields" not in s.get("pods")[0]["metadata"]
    assert set(s.objects) == set(RESOURCES) and s.missing == {}
    assert {m for m, _, _ in api.asked} == {"GET"} and not any("secret" in p for _, p, _ in api.asked)


def test_what_cannot_be_read_is_said_and_costs_nothing_else(monkeypatch):
    Api(monkeypatch, {"/api/v1/nodes": 403, "/api/v1/services": TimeoutError("slow"), "/api/v1/events": 500,
                      RESOURCES["certificates"][0]: 404, RESOURCES["jobs"][0]: 404})
    s = checkup.snapshot(CLIENTS)
    assert s.missing == {"nodes": "no permission", "services": "no answer in time", "events": "the API server said 500",
                         "jobs": "this cluster does not have it"}
    assert s.objects["certificates"] == []  # not installed: nothing to check, nothing missing
    assert "pods" in s.objects and "nodes" not in s.objects


def test_half_a_list_is_not_a_list(monkeypatch):
    calls = []

    def request(api, method, path, *, params=None, body=None, timeout=None):
        if path == "/api/v1/pods":
            calls.append(1)
            if len(calls) == 2:
                return 410, b'{"message": "expired"}'
            return 200, json.dumps({"metadata": {"continue": "x"}, "items": [pod("a")]}).encode()
        return 200, b'{"items": []}'

    monkeypatch.setattr(kube, "request", request)
    s = checkup.snapshot(CLIENTS)
    assert "pods" not in s.objects and "pods" in s.missing  # a check must not take half the pods for all of them


def test_a_cluster_that_does_not_answer_raises(monkeypatch):
    Api(monkeypatch, default=200, answers={p: ConnectionError("refused") for p, _ in RESOURCES.values()})
    with pytest.raises(ConnectionError):
        checkup.snapshot(CLIENTS)


def test_health_and_metrics(monkeypatch):
    Api(monkeypatch, {"/readyz": "[+]ping ok\n[-]etcd failed: reason withheld\n[+]log ok\nreadyz check failed\n"})
    prom = SimpleNamespace(query=lambda q, at=None: [{"metric": {}, "value": [0, "0.5"]}] if "SERVFAIL" in q else [])
    s = checkup.snapshot(CLIENTS, prom=prom)
    assert s.health == {"ping": "ok", "etcd": "failed: reason withheld", "log": "ok"}
    assert list(s.metrics) == ["dns_servfail"]


def _report(n=1, **kw):
    f = Finding(**{"check": "dns_down", "area": "dns", "severity": "broken", "ref": "kube-system/deployment/coredns",
                   "title": "Cluster DNS is down", "cause": "both pods were OOMKilled", "next_step": "raise the limit",
                   "command": "kubectl -n kube-system get pods", "evidence": ["OOMKilled twice"], **kw})
    return Report([f] * n, {"dns": 4, "nodes": 6}, [{"check": "x", "area": "storage", "why": "pods: no permission"}])


def _shown(report, **kw):
    con = Console(width=110, record=True, theme=THEME, file=io.StringIO())
    checkup.render(con, report.to_dict(), **kw)
    return con.export_text()


def test_it_shows_what_is_wrong_why_and_what_to_do():
    out = _shown(_report())
    for words in ("Cluster DNS is down", "both pods were OOMKilled", "raise the limit", "kubectl -n kube-system get pods"):
        assert words in out
    assert "OOMKilled twice" not in out and "OOMKilled twice" in _shown(_report(), everything=True)
    assert "not checked: Storage" in out


def test_a_long_list_is_cut_and_says_so():
    out = _shown(_report(9))
    assert out.count("Cluster DNS is down") == checkup.SHOWN and f"{9 - checkup.SHOWN} more" in out
    assert _shown(_report(9), everything=True).count("Cluster DNS is down") == 9


def test_notices_wait_for_everything():
    out = _shown(_report(severity="notice"))
    assert "Cluster DNS is down" not in out and "1 more" in out


def test_a_healthy_cluster_is_one_line():
    out = _shown(Report([], {"dns": 4, "nodes": 6}, []))
    assert "10 checks" in out and len([x for x in out.splitlines() if x.strip()]) == 1


def test_one_namespace_keeps_its_own_findings_and_the_clusters():
    fs = [("web", ["shop"]), ("api", ["other"]), ("both", ["other", "shop"]), ("node/n1", []), ("coredns", ["kube-system"])]
    r = Report([Finding("c", "nodes", "broken", ref, ref, "", "", namespaces=ns) for ref, ns in fs], {}, [])
    assert [f.ref for f in checkup.only_for(r, ["shop"]).findings] == ["web", "both", "node/n1", "coredns"]
    assert checkup.only_for(r, None) is r


def test_what_follows_is_shown_under_the_cause():
    also = [{"check": "x", "ref": "r", "title": f"Service {i} has no pods", "severity": "broken"} for i in range(4)]
    out = _shown(_report(also=also))
    assert "Service 0 has no pods" in out and "Service 3" not in out and "+3 more" in out
    assert "Service 3 has no pods" in _shown(_report(also=also), everything=True)


def _brief(findings, casualties=()):
    return {"casualties": list(casualties), "still_dying": 0, "window": {"words": "Last 24 hours", "seconds": 86400},
            "totals": {"workloads": 3, "restarts": 0}, "cluster": {**_report().to_dict(), "findings": findings}}


def test_the_headline_says_when_the_cluster_itself_is_broken():
    from sniffdog.brief_cli import headline

    f = _report().to_dict()["findings"][0]
    assert headline(_brief([f]), "dev") == ("1 thing is broken in the cluster itself on dev. Last 24 hours: "
                                            "nothing died.")
    assert headline(_brief([{**f, "severity": "at_risk"}]), "dev").startswith("Nothing died")


def test_a_check_that_fails_never_costs_the_brief(monkeypatch):
    from sniffdog import brief_cli

    monkeypatch.setattr(brief_cli, "_prometheus", lambda c: None)
    monkeypatch.setattr(checkup, "snapshot", lambda *a, **k: 1 / 0)
    judge, read = brief_cli.cluster_check(CLIENTS, None, 0.0)
    got = judge()
    assert got["findings"] == [] and "ZeroDivisionError" in got["error"] and read == {}  # the brief reads for itself then


def test_an_agent_can_ask_about_one_area(monkeypatch):
    from sniffdog import brief_cli, kit, look

    monkeypatch.setattr(kit, "kube", lambda **k: CLIENTS)
    monkeypatch.setattr(brief_cli, "_prometheus", lambda c: None)
    monkeypatch.setattr(checkup, "check", lambda *a, **k: _report())
    assert len(look.check_cluster("dns")["findings"]) == 1 and look.check_cluster("nodes")["findings"] == []
    with pytest.raises(ValueError, match="no area"):
        look.check_cluster("weather")


def test_what_needs_prometheus_is_said_apart():
    from backend.harness.checks.base import NO_METRICS

    r = Report([], {"dns": 4}, [{"check": "a", "area": "network", "why": NO_METRICS},
                                {"check": "b", "area": "dns", "why": NO_METRICS}])
    out = _shown(r)
    assert "2 more need Prometheus" in out and "not checked: " not in out


def test_nothing_checked_is_never_a_green_tick():
    skipped = [{"check": "a", "area": "dns", "why": "pods: no permission"}]
    assert "✓" not in _shown(Report([], {}, skipped)) and "could not be checked" in _shown(Report([], {}, skipped))
    part = _shown(Report([], {"nodes": 3}, skipped))
    assert "✓" not in part and "what could be read" in part and "Cluster DNS" in part


def test_a_cluster_that_is_gone_is_noticed_at_once(monkeypatch):
    api = Api(monkeypatch, {"/version": ConnectionError("refused")})
    with pytest.raises(ConnectionError):
        checkup.snapshot(CLIENTS)
    assert len(api.asked) == 1  # not 38 timeouts


def test_an_agent_gets_whole_findings_and_always_what_was_not_checked():
    from sniffdog.look import cluster_report

    r = _report(40, covers={f"shop/pod/{i}" for i in range(300)}).to_dict()
    out = cluster_report(r, 6000)
    text = json.dumps(out, indent=1)
    assert len(text) <= 6000 and list(out)[:2] == ["checked", "not_checked"] and "covers" not in text
    assert out["not_checked"] == {"Storage": ["pods: no permission"]}
    assert out["findings"] and out["more_findings"] == 40 - len(out["findings"])
    assert len(cluster_report(r)["findings"]) == 40


def test_every_way_the_brief_is_sent_says_what_is_broken(monkeypatch):
    from sniffdog import brief_cli, reports

    b = _brief(_report().to_dict()["findings"])
    b.update(heading=[], also_noticed=[], sources={"prometheus": False, "blackbox": False}, scope="all", notes=[],
             missing=[], window={"words": "Last 24 hours", "seconds": 86400, "since": "", "until": ""})
    page = brief_cli.to_html(b, "dev", 0.0)
    assert "Cluster DNS is down" in page and "raise the limit" in page and "quiet night" not in page
    assert "Cluster DNS is down" in json.dumps(brief_cli.slack_payload(b, "dev", 0.0))
    monkeypatch.setattr(reports, "open_sandboxes", lambda now: [])
    monkeypatch.setattr(reports, "waiting_approval", lambda: [])
    assert "Cluster DNS is down" in reports.handover(b, [], [], "dev", 0.0)
