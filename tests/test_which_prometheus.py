"""Which Prometheus of a cluster Sniffdog believes. Whoever can make a Service can call it prometheus, so a name is not enough:
the one that was used stays, marks of a real installation go before a name, and nobody who was only found is given a login."""

import asyncio
import json
import re
from types import SimpleNamespace as NS

import pytest

from backend.harness import kube, stores
from backend.harness import prometheus as P
from backend.harness.prometheus import PromService

CHART = {"app.kubernetes.io/name": "prometheus", "app.kubernetes.io/managed-by": "Helm", "helm.sh/chart": "prometheus-27.1.0"}


class Cluster:
    """An API server with Services, pods, and what answers behind each Service."""

    def __init__(self) -> None:
        self.items, self.pods, self.behind, self.asked, self.headers = [], {}, {}, [], {}

    def service(self, where: str, *, labels=None, pods=(), says=lambda q: [{"metric": {}, "value": [0, "1"]}], selector=None, port=9090):
        """``says``: what it answers to a query, or an HTTP status when it does not."""
        ns, name = where.split("/")
        self.items = [i for i in self.items if (i["metadata"]["namespace"], i["metadata"]["name"]) != (ns, name)] + [{
            "metadata": {"namespace": ns, "name": name, "labels": labels or {}},
            "spec": {"clusterIP": "10.0.0.1", "ports": [{"name": "web", "port": port}], "selector": selector or {"app": f"{ns}-{name}"}}}]
        self.pods.setdefault(ns, []).extend(pods)
        self.behind[where] = says

    def gone(self, where: str) -> None:
        self.items = [i for i in self.items if f"{i['metadata']['namespace']}/{i['metadata']['name']}" != where]
        self.behind.pop(where)

    def request(self, api, method, path, params=None, more_headers=None, **kw):
        self.asked.append(path)
        if path.startswith("/api/v1/nodes"):
            return 200, b'{"items": []}'
        if found := re.match(r"/api/v1/namespaces/([^/]+)/pods", path):
            return 200, json.dumps({"items": [{"metadata": {"name": n}} for n in self.pods.get(found[1], [])]}).encode()
        found = re.match(r"/api/v1/namespaces/([^/]+)/services/([^:]+):", path)
        where = f"{found[1]}/{found[2]}"
        self.headers.setdefault(where, []).append(more_headers or {})
        says = self.behind.get(where, 404)
        query = dict(params or {}).get("query", "")
        said = says if isinstance(says, int) else [] if query.startswith("count by") else says(query)
        if isinstance(said, int):
            return said, json.dumps({"kind": "Status", "code": said}).encode()
        return 200, json.dumps({"status": "success", "data": {"result": said}}).encode()


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    from sniffdog import backends

    for name in ("URL", "TOKEN", "HEADERS", "USER", "PASSWORD", "ONLY"):
        monkeypatch.setenv(f"SNIFFDOG_PROMETHEUS_{name}", "")
        monkeypatch.delenv(f"SNIFFDOG_PROMETHEUS_{name}")
    c = Cluster()
    monkeypatch.setattr(backends, "HOME", tmp_path)
    monkeypatch.setattr(kube, "get_json", lambda api, path, *a, **k: {"items": c.items} if path.endswith("/services") else (_ for _ in ()).throw(kube.ApiError(404, "", b"")))
    monkeypatch.setattr(kube, "request", c.request)
    monkeypatch.setattr(kube, "api_client", lambda *a, **k: NS())
    monkeypatch.setattr(kube, "current_context", lambda *a: "prod")
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "c1")
    P._NEWS.clear()
    P.forget_prometheus()
    yield c
    P.forget_prometheus()
    P._NEWS.clear()


def find(again: bool = True):
    """What the next command finds."""
    if again:
        P.forget_prometheus()
    found = P.find_prometheus(NS())
    return found and found.at


# ── marks go before names ────────────────────────────────────────────────────

@pytest.mark.parametrize("impostor", [{}, CHART])  # labels can be copied
def test_a_service_that_only_has_the_name_does_not_win(cluster, impostor):
    """Its namespace comes first in the alphabet, and applications run there."""
    cluster.service("aaa/prometheus", labels=impostor, pods=["checkout-5d4f8b7c9-x2x4z", "prometheus-0"])
    cluster.service("infra/prometheus", labels=CHART, pods=["prometheus-server-6c7d8b9f4-x2x4z", "grafana-0", "kube-state-metrics-7b544877d5-z7k2p"])
    assert find() == "infra/prometheus" and P.news() == ""


def test_a_namespace_of_ones_own_does_not_win_over_the_usual_ones(cluster):
    """Nothing but a pod called prometheus, and the chart's labels: all of that can be made by whoever has a namespace."""
    cluster.service("anna/prometheus", labels=CHART, pods=["prometheus-0"])
    cluster.service("monitoring/prometheus", pods=["prometheus-0"])
    assert find() == "monitoring/prometheus" and P.news() == ""
    cluster.gone("monitoring/prometheus")
    cluster.service("infra/prometheus", labels=CHART, pods=["prometheus-0"])
    P.remember(None)
    assert find() == "anna/prometheus" and "infra/prometheus looks just as right" in P.news()  # nothing tells them apart: that is said


def test_one_without_labels_that_scrapes_itself_is_real_where_only_monitoring_runs(cluster):
    itself = lambda q: [{"metric": {}, "value": [0, "1"]}]  # noqa: E731
    nothing = lambda q: [] if "job=~" in q else itself(q)  # noqa: E731
    cluster.service("aaa/prometheus", pods=["prometheus-0"], says=nothing)  # alone there, but nothing says that it is one
    cluster.service("infra/prometheus", pods=["prometheus-0"], says=itself)
    assert find() == "infra/prometheus"


def test_thanos_by_name_does_not_win_over_a_real_one_either(cluster):
    cluster.service("shop/thanos-query", pods=["checkout-5d4f8b7c9-x2x4z"], port=9090)
    cluster.service("observability/vmsingle-main", port=8429, pods=["vmsingle-main-0"])
    assert find() == "observability/vmsingle-main"


def test_when_the_real_one_is_down_no_other_takes_its_place(cluster):
    cluster.service("monitoring/prometheus", says=503)
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    assert find() is None
    problem, fix = P.why_none()
    assert "monitoring/prometheus, but no running pod behind it" in problem and "There is also shop/prometheus" in fix and "sniffdog connect" in fix


def test_the_only_one_is_taken_wherever_it_is(cluster):
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    assert find() == "shop/prometheus" and P.news() == ""
    assert not any("/pods" in p for p in cluster.asked)  # there is nothing to weigh


def test_two_that_look_just_as_right_are_both_named(cluster, caplog):
    from sniffdog import doctor

    cluster.service("monitoring/prometheus-apps", selector={"app.kubernetes.io/name": "prometheus", "prometheus": "apps"})
    cluster.service("monitoring/prometheus-infra", selector={"app.kubernetes.io/name": "prometheus", "prometheus": "infra"})
    assert find() == "monitoring/prometheus-apps"
    said = "The metrics come from monitoring/prometheus-apps. monitoring/prometheus-infra looks just as right: sniffdog connect chooses between them"
    assert P.news() == said and said in caplog.text and P.news() == ""
    assert find() == "monitoring/prometheus-apps" and P.news() == ""  # said once
    check = doctor.check_metrics(NS())
    assert check.ok and "monitoring/prometheus-infra looks just as right: `sniffdog connect` chooses between them." in check.more


def test_the_operators_second_service_is_the_same_prometheus(cluster):
    cluster.service("monitoring/kps-prometheus", selector={"app.kubernetes.io/name": "prometheus", "operator.prometheus.io/name": "kps"})
    cluster.service("monitoring/prometheus-operated", labels={"operated-prometheus": "true"}, selector={"app.kubernetes.io/name": "prometheus"})
    assert find() and P.news() == ""


# ── the one that was used stays ──────────────────────────────────────────────

def test_the_one_that_was_used_stays_for_as_long_as_it_answers(cluster, monkeypatch, caplog):
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    assert find() == "shop/prometheus"
    cluster.service("monitoring/prometheus", labels=CHART)
    cluster.asked.clear()
    assert find() == "shop/prometheus" and P.news() == "" and len(cluster.asked) < 8
    monkeypatch.setattr(kube, "current_context", lambda *a: "another name for the same cluster")
    assert find() == "shop/prometheus"
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "c2")  # the same name, and another cluster
    assert find() == "monitoring/prometheus" and P.news() == ""
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "c1")
    cluster.gone("shop/prometheus")
    assert find() == "monitoring/prometheus"
    said = "The metrics now come from monitoring/prometheus; before it was shop/prometheus. If that is not yours: sniffdog connect"
    assert P.news() == said and caplog.text.count(said) == 1
    assert find() == "monitoring/prometheus" and P.news() == "" and caplog.text.count(said) == 1


def test_what_somebody_chose_is_never_replaced(cluster):
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    cluster.service("monitoring/prometheus", labels=CHART)
    P.remember(PromService("shop", "prometheus", 9090), by="person")
    assert find() == "shop/prometheus"
    cluster.behind["shop/prometheus"] = 503
    assert find() is None and "shop/prometheus, but no running pod" in P.why_none()[0] and "sniffdog connect" in P.why_none()[1]
    cluster.behind["shop/prometheus"] = lambda q: [{"metric": {}, "value": [0, "1"]}]
    assert find() == "shop/prometheus" and P.news() == ""


# ── who gets a login ─────────────────────────────────────────────────────────

def test_a_header_goes_only_to_the_one_that_was_used_before_or_chosen(cluster, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_HEADERS", "X-Scope-OrgID=team-a,X-Api-Key=SECRET")
    cluster.service("monitoring/prometheus", labels=CHART)
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    found = P.find_prometheus(NS())
    with found.client() as http:
        http.get("/api/v1/query", params={"query": "up"})
    assert not any("SECRET" in str(h) for h in cluster.headers["monitoring/prometheus"]) and "shop/prometheus" not in cluster.headers
    assert find() == "monitoring/prometheus"  # used before
    assert cluster.headers["monitoring/prometheus"][-1].get("X-Api-Key") == "SECRET"


def test_openshifts_login_is_sent_only_after_somebody_said_so(cluster, monkeypatch):
    monkeypatch.setattr(stores, "openshift", lambda api: ("https://thanos.apps.example.com", {"Authorization": "Bearer sha256~x"}))
    tried = []
    monkeypatch.setattr(P, "trouble", lambda endpoint, timeout=0: tried.append(endpoint))
    assert find() is None and not tried and "sniffdog connect" in P.why_none()[1] and "OpenShift" in P.why_none()[0]
    [own] = P.candidates(NS())
    P.remember(own, by="person")
    P.forget_prometheus()
    found = P.find_prometheus(NS())
    assert found.at == "https://thanos.apps.example.com" and found.headers == {"Authorization": "Bearer sha256~x"}
    monkeypatch.setattr(stores, "openshift", lambda api: ("https://somewhere.else", {"Authorization": "Bearer sha256~x"}))
    assert find() is None  # not the one that was chosen


def test_what_was_only_found_on_this_machine_gets_no_login_either(cluster, monkeypatch):
    from sniffdog import connect_cli, kit

    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_TOKEN", "SECRET")
    seen = []
    monkeypatch.setattr(P, "trouble", lambda endpoint, timeout=0: seen.append(dict(endpoint.headers)))
    assert connect_cli._measure_at(kit.console(), "http://127.0.0.1:9090", quiet=True) and seen == [{}]
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_TOKEN", "SECRET")
    assert connect_cli._measure_at(kit.console(), "http://127.0.0.1:9090") and seen[-1] == {"Authorization": "Bearer SECRET"}  # somebody chose it


# ── sniffdog connect ─────────────────────────────────────────────────────────

def connected(problem: str = "", metrics: str = ""):
    from sniffdog import connect

    return connect.Found(clusters=[connect.Cluster("prod", "k", "https://x", True, current=True)], metrics=metrics, metrics_problem=problem)


def test_connect_offers_everything_that_could_be_it(cluster, monkeypatch):
    from sniffdog import cli, connect_cli, kit

    cluster.service("monitoring/prometheus", labels=CHART)
    cluster.service("shop/prometheus", pods=["checkout-5d4f8b7c9-x2x4z"])
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)
    asked = []

    def pick(question, options, default):
        asked.append(([label for _, label in options], default.where))
        return next(value for value, label in options if label.startswith(choice))
    monkeypatch.setattr(connect_cli, "pick", pick)
    choice = "monitoring/prometheus"
    assert connect_cli.choose_metrics(kit.console(), connected(metrics=find()), True) == ""
    assert asked[0] == (["monitoring/prometheus, in the cluster", "shop/prometheus, in the cluster", "at another address", "nowhere yet"], "monitoring/prometheus")
    assert P.recall()["by"] == "person"
    choice = "shop/prometheus"
    assert connect_cli.choose_metrics(kit.console(), connected(metrics=find()), True) == "metrics from shop/prometheus (found in the cluster)"
    assert find() == "shop/prometheus" and P.recall()["by"] == "person"
    cluster.behind["shop/prometheus"] = 503
    choice = "monitoring/prometheus"  # a choice that does not work leaves things as they were
    cluster.behind["monitoring/prometheus"] = 503
    assert connect_cli.choose_metrics(kit.console(), connected(problem="x"), True) == "" and P._as_service(P.recall()).where == "shop/prometheus"


def test_with_one_prometheus_connect_asks_nothing(cluster, monkeypatch):
    from sniffdog import cli, connect_cli, kit

    cluster.service("monitoring/prometheus", labels=CHART)
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)
    monkeypatch.setattr(connect_cli, "pick", lambda *a: pytest.fail("nothing to ask"))
    assert connect_cli.choose_metrics(kit.console(), connected(metrics=find()), True) == ""


# ── a verdict and where its numbers come from ────────────────────────────────

def test_a_test_that_began_elsewhere_has_no_numbers_here(cluster):
    cluster.service("monitoring/prometheus", labels=CHART, says=lambda q: [{"metric": {}, "value": [__import__("time").time(), "5"]}])
    source = P.find_prometheus(NS()).source()
    entity, side = "k8s/shop/checkout", "k8s/shop/checkout-sdt1a2b3c"

    async def test():
        source.read_alike([entity, side], {}, began_at="monitoring/prometheus")
        assert await source.read(side, "memory_usage") == 5.0
        source.read_alike([entity, side], {}, began_at="shop/prometheus")
        few = P.pods_entity("shop", ["checkout-5d4f8b7c9-x2x4z"])
        assert [await source.read(e, "memory_usage") for e in (entity, side, few)] == [None] * 3 and await source.read_pods(side, "memory_usage") == {}
        source.read_alike([entity, side], None)
        assert await source.read(entity, "memory_usage") == 5.0
    asyncio.run(test())


def test_the_receipt_and_the_verdict_say_where_the_numbers_came_from():
    from backend.harness import receipts

    from .test_app_metrics import Named
    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    ref.harness.metrics = Named(ref.harness.metrics, {})
    ref.harness.metrics.at = "monitoring/prometheus"
    run(ref.approve(s["submission_id"], by="alice"))
    view, receipt = ref.view(s["submission_id"]), ref.workspace.issue_receipt(s["contract_id"])
    assert view["words"] == "proven" and view["metrics_at"] == receipt["proof"]["metrics_at"] == "monitoring/prometheus"
    assert "**Metrics from:** `monitoring/prometheus`" in receipts.render_markdown(receipt)


def test_a_test_whose_metrics_move_ends_without_a_verdict():
    """The program died in the middle of it, and the one that goes on finds another Prometheus."""
    from .test_app_metrics import Named
    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")

    class Moves(Named):
        polls, gone = 0, False

        @property
        def at(self):
            return "monitoring/prometheus" if self.polls < 4 else "shop/prometheus"

        def read_alike(self, entities, readings, began_at=""):
            self.polls += 1
            self.gone = readings is not None and began_at not in ("", self.at)

        async def read(self, entity, metric):
            return None if self.gone else await self.inner.read(entity, metric)

        async def read_pods(self, entity, metric):
            return {} if self.gone else await self.inner.read_pods(entity, metric)
    ref.harness.metrics = Moves(ref.harness.metrics, {})
    run(ref.approve(s["submission_id"], by="alice"))
    view = ref.view(s["submission_id"])
    assert view["words"] == "couldn't tell" and "came from monitoring/prometheus when the test began, and come from shop/prometheus now" in view["sentence"]
