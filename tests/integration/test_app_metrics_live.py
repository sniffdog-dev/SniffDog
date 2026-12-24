"""Errors, latency and traffic of real apps, read by a real Prometheus: the numbers, and whole fixes from submission to receipt.

Skipped without the program itself: put ``prometheus`` on the PATH, or name it in SNIFFDOG_PROMETHEUS_BIN. No cluster is needed."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import time
import types
import urllib.parse

import pytest

from backend.harness import FixHarness, FixMemory
from backend.harness import families as F
from backend.harness import prometheus as P
from backend.harness import receipts, stores
from backend.harness.causal import CausalConfig, arm_names
from backend.harness.collab import Workspace
from backend.harness.metrics import StoreMetricSource
from backend.harness.referee import Referee, Submission
from tests import app_metrics_world as W
from tests.harness_helpers import FakeClock, RealishExecutor

pytestmark = pytest.mark.skipif(not W.binary(), reason="needs the prometheus program (SNIFFDOG_PROMETHEUS_BIN)")
KNOWN = W.everything()
RUNNING = [("checkout-7d9c6b7f5-2b4c6", "bad"), ("checkout-7d9c6b7f5-4d6f8", "bad"), ("checkout-7d9c6b7f5-6g8h2", "bad")]
COPIES = [("checkout-sdt1a2b3c-5f6d7c8b9-ttttt", "good"), ("checkout-sdt1a2b3c-5f6d7c8b9-qqqqq", "good"),
          ("checkout-sdb1a2b3c-6c7d8b9f4-vvvvv", "bad"), ("checkout-sdb1a2b3c-6c7d8b9f4-wwwww", "bad")]
APP = W.library("http_requests_total", "http_request_duration_seconds", "code")
BAD, GOOD = W.requests("bad"), W.requests("good")


def text(*blocks: list[str]) -> list:
    return W.parse("\n".join(line for block in blocks for line in block))


@pytest.fixture(scope="module")
def prom(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = W.Prometheus(tmp_path_factory.mktemp("prometheus"), port)
    for family in KNOWN:
        put(p, family, RUNNING + COPIES)
    time.sleep(1)
    yield p
    p.stop()


def put(p: W.Prometheus, family: str, pods: list, speeds=(.85, .9, .95, 1.0, 1.05, 1.1, 1.15)) -> None:
    for (pod, kind), speed in zip(pods, speeds):
        p.pod(family, pod, KNOWN[family][kind], speed=speed / 60, named=W.FROM_OUTSIDE.get(family))


def near(value, want, off=0.02) -> bool:
    return value is not None and abs(value - want) <= max(off * abs(want), 0.02)


def p99(series: list, name: str) -> float:
    """The 99th percentile of the text's own buckets, all of them together, in milliseconds: worked out without Prometheus."""
    at: dict[float, float] = {}
    for n, labels, v in series:
        if n == name + "_bucket" and labels.get("reporter") != "source" and labels.get("direction") != "outbound":
            end = float(labels["le"].replace("+Inf", "inf"))
            at[end] = at.get(end, 0) + v
    ends = sorted(at)
    rank = 0.99 * at[ends[-1]]
    i = next(i for i, end in enumerate(ends) if at[end] >= rank)
    low, before = (ends[i - 1], at[ends[i - 1]]) if i else (0.0, 0.0)
    value = low if i == len(ends) - 1 else low + (ends[i] - low) * (rank - before) / (at[ends[i]] - before)
    return value * (1 if re.search(r"milliseconds|_ms$|server_duration$", name) else 1000)


async def look(p, namespace: str, workload: str = "checkout", metrics=F.METRICS, **kw):
    s = P.PrometheusMetricSource(p.url, **kw)
    try:
        entity = f"k8s/{namespace}/{workload}"
        return await s.found(entity), {m: await s.read(entity, m) for m in metrics}, {m: await s.read_pods(entity, m) for m in metrics}
    finally:
        await s.aclose()


@pytest.mark.parametrize("family", sorted(KNOWN))
def test_errors_and_latency_come_out_right_for_every_family(prom, family):
    async def test():
        s, entity = P.PrometheusMetricSource(prom.url), f"k8s/{family}/checkout"
        chosen = await s.reading(entity, F.METRICS)
        s.read_alike([entity, entity + "-sdt1a2b3c", entity + "-sdb1a2b3c"], chosen)
        for kind, copy, share in (("good", "-sdt1a2b3c", 2.0), ("bad", "-sdb1a2b3c", 20.0)):
            errors = await s.read(entity + copy, "error_rate")
            assert near(errors, share, 0.06)
            each = await s.read_pods(entity + copy, "error_rate")
            assert len(each) == 2 and all(near(v, errors) for v in each.values())
            sent = await s.read_traffic(entity + copy)
            assert len(sent) == 2 and near(sum(sent.values()), await s.read(entity + copy, "requests_per_second"))
            latency = await s.read(entity + copy, "p99_latency")
            if "p99_latency" in chosen:
                assert near(latency, p99(KNOWN[family][kind], chosen["p99_latency"]["from"]))
                assert len(await s.read_pods(entity + copy, "p99_latency")) == 2
            else:
                assert latency is None
        await s.aclose()
    asyncio.run(test())


# ── whole fixes ──────────────────────────────────────────────────────────────

async def fix(prom, monkeypatch, family: str, metric: str, better: bool):
    """From the submission to the receipt, at the pace of a pretend clock that began 40 minutes ago."""
    clock, base = FakeClock(), prom.now - 40 * 60

    class Then(P.PrometheusMetricSource):
        async def _answer(self, path, params, about):
            return await super()._answer(path, {"time": f"{base + clock.now():.3f}", **params} if path.endswith("/query") else params, about)
    monkeypatch.setattr(P, "time", types.SimpleNamespace(time=lambda: base + clock.now(), monotonic=clock.now))
    monkeypatch.setattr(P, "ahead", lambda response: 0.0)
    ex, memory = RealishExecutor(), FixMemory(":memory:")
    ex.seed(family, "checkout", replicas=3)
    ref = Referee(FixHarness(memory, [], P.RoutingMetricSource(Then(prom.url), StoreMetricSource(None)), ex, poll_interval=15.0, clock=clock.now,
                             sleep=clock.sleep, causal=CausalConfig(warmup_seconds=130.0)), workspace=Workspace(memory))
    agent, _ = ref.workspace.create_agent("bits")
    sent = await ref.submit(Submission(workload={"namespace": family, "deployment": "checkout"}, change=[{"container": "app", "env": {"RETRIES": "0"}}],
                                       claim={"metric": metric, "direction": "down", "min_effect_pct": 30}), agent)
    if sent["status"] == "blocked":
        return sent, None, None
    copies = arm_names(memory.get_attempt(sent["contract_id"]).contract)
    put(prom, family, [(f"{copies[role]}-5f6d7c8b9-bb{i + 2}xx", kind) for role, kind in (("treatment", "good" if better else "bad"), ("baseline", "bad"))
                       for i in range(sent["copies"]["copies"])])
    await ref.approve(sent["submission_id"], by="alice")
    return sent, ref.view(sent["submission_id"]), ref.workspace.issue_receipt(sent["contract_id"])


@pytest.mark.parametrize("family", ["istio", "linkerd", "spring", "dotnet-builtin", "py-otel", "node-express", "py-fastapi", "go-grpc", "beyla"])
@pytest.mark.parametrize("metric", ["error_rate", "p99_latency"])
@pytest.mark.parametrize("better", [True, False])
def test_a_real_fix_is_proven_and_a_useless_one_is_not(prom, monkeypatch, family, metric, better):
    _, view, receipt = asyncio.run(fix(prom, monkeypatch, family, metric, better))
    assert view["words"] == "proven" if better else view["words"] in ("not proven", "couldn't tell"), view["sentence"]
    assert receipts.verify(receipt) == []
    assert receipt["proof"]["measured"]["metrics"][0]["from"] == view["read_from"]


def test_where_nothing_can_measure_it_the_reason_is_said_before_anybody_approves(prom, monkeypatch):
    sent, _, _ = asyncio.run(fix(prom, monkeypatch, "spring-as-it-comes", "p99_latency", True))
    assert sent["status"] == "blocked" and "percentiles-histogram.http.server.requests=true" in sent["reason"]


# ── awkward situations ───────────────────────────────────────────────────────

def test_a_mesh_around_an_app_that_counts_too(prom):
    for pod, _ in RUNNING[:2]:
        prom.pod("both", pod, text(W.istio(*BAD), APP(*BAD)), container="istio-proxy", speed=1 / 40)
        prom.pod("aside", pod, [*text(APP(*BAD)), *((n, labels, v * .01) for n, labels, v in text(W.istio(BAD[0], 0)))], speed=1 / 40)
    found, levels, _ = asyncio.run(look(prom, "both"))
    assert found.readings["error_rate"]["from"] == "istio_requests_total" and near(levels["error_rate"], 20) and near(levels["requests_per_second"], 20)
    found, levels, _ = asyncio.run(look(prom, "aside"))
    assert found.readings["error_rate"]["from"] == "http_requests_total" and near(levels["error_rate"], 20)


def test_restarts_two_containers_two_scrapes_and_no_error_yet(prom):
    for pod, _ in RUNNING[:2]:
        prom.pod("again", pod, text(APP(*BAD)), speed=1 / 40, restarted=60)
        prom.pod("boxes", pod, text(APP(*BAD)), speed=1 / 40, container="nginx")
        prom.pod("boxes", pod, text(APP(BAD[0], 0)), speed=1 / 50, container="app")
        prom.pod("twice", pod, text(APP(*BAD)), speed=1 / 40, job="a")
        prom.pod("twice", pod, text(APP(*BAD)), speed=1 / 40, container="", job="b")
        prom.pod("calm", pod, text(APP(BAD[0], 0)), speed=1 / 40)
        prom.pod("broke", pod, text(W.histogram("http_server_request_duration_seconds", {"http_response_status_code": "200"}, [.01] * 320, W.OTEL),
                                    W.histogram("http_server_request_duration_seconds", {"error_type": "Timeout"}, [.01] * 80, W.OTEL)), speed=1 / 40)
    for namespace, errors in (("again", 20), ("boxes", 20), ("twice", 20), ("calm", 0), ("broke", 20)):
        _, levels, each = asyncio.run(look(prom, namespace))
        assert near(levels["error_rate"], errors), namespace
        assert near(levels["requests_per_second"], 20, 0.05), namespace
        assert len(each["error_rate"]) == 2 and all(near(v, errors) for v in each["error_rate"].values()), namespace


def test_the_pods_of_a_statefulset(prom):
    for i in range(3):
        prom.pod("sets", f"db-{i}", text(APP(*BAD)), speed=1 / 40)
    _, levels, each = asyncio.run(look(prom, "sets", "statefulset/db"))
    assert near(levels["error_rate"], 20) and sorted(each["error_rate"]) == ["db-0", "db-1", "db-2"]


def measured(memory: float, cpu: float, limit: dict | None = None, restarts: float = 0.0) -> dict:
    """What Kubernetes itself measures of a container: megabytes, cores, and restarts an hour. ``limit``: megabytes and cores."""
    limits = [("kube_pod_container_resource_limits", {"resource": r}, v) for r, v in
              ({"memory": limit["memory"] * 1e6, "cpu": limit["cpu"]} if limit else {}).items()]
    return {"series": [("container_cpu_usage_seconds_total", {}, cpu * 3600), ("kube_pod_container_status_restarts_total", {}, restarts),
                       ("container_network_receive_bytes_total", {}, 1e6)], "speed": 1 / 3600,
            "steady": [("container_memory_working_set_bytes", {}, memory * 1e6), ("kube_pod_status_ready", {"condition": "true"}, 1.0), *limits]}


def test_neighbours_whose_names_begin_alike_are_not_counted(prom):
    size = {"memory": 1000, "cpu": 1}
    for pod in ("api-5d4f8b7c9-x2x4z", "api-5d4f8b7c9-z7k2p"):
        prom.pod("near", pod, **measured(500, .5, size, restarts=6))
        prom.pod("near", pod, text(APP(*GOOD)), speed=1 / 40, job="app")
    for pod in ("api-redis-0", "api-agent-x7k2p", "api-migrate-abcde"):  # a StatefulSet's, a DaemonSet's and a Job's
        prom.pod("near", pod, **measured(990, .99, size, restarts=600))
        prom.pod("near", pod, text(APP(*BAD)), speed=1 / 4, job="app")

    async def test():
        s, entity = P.PrometheusMetricSource(prom.url), "k8s/near/api"
        for metric, want in (("memory_usage", 50), ("memory_working_set", 1e9 / 1048576), ("cpu_usage", 50), ("restart_count", 2), ("readiness_failures", 0),
                             ("error_rate", 2), ("requests_per_second", 20)):
            assert near(await s.read(entity, metric), want, 0.06), metric
            assert sorted(await s.read_pods(entity, metric)) == ["api-5d4f8b7c9-x2x4z", "api-5d4f8b7c9-z7k2p"], metric
            spread = await s.known_spread(entity, metric)
            assert spread is None or spread.pods == 2, metric
        assert len(await s.read_traffic(entity)) == 2
        await s.aclose()
    asyncio.run(test())


def test_a_sidecar_without_a_limit_is_not_measured_against_the_apps(prom):
    """Found in a review: 80 % instead of 50 % with Linkerd's proxy, which has no limit unless somebody sets one."""
    size = {"memory": 1000, "cpu": 1}
    prom.pod("meshed", "checkout-5d4f8b7c9-x2x4z", **measured(500, .5, size))
    prom.pod("meshed", "checkout-5d4f8b7c9-x2x4z", **measured(300, .3), container="linkerd-proxy")
    prom.pod("meshed", "checkout-5d4f8b7c9-z7k2p", **measured(500, .5, size))
    prom.pod("meshed", "checkout-5d4f8b7c9-z7k2p", steady=[("kube_pod_container_resource_limits", {"resource": "memory"}, 4e9)], series=[],
             container="ended")  # a limit, and nothing that uses it
    prom.pod("meshed", "free-5d4f8b7c9-x2x4z", **measured(500, .5))  # no limit at all
    _, levels, each = asyncio.run(look(prom, "meshed", metrics=("memory_usage", "cpu_usage", "memory_working_set")))
    assert near(levels["memory_usage"], 50) and near(levels["cpu_usage"], 50, 0.03) and near(levels["memory_working_set"], 1300e6 / 1048576)
    assert all(near(v, 50, 0.03) for m in ("memory_usage", "cpu_usage") for v in each[m].values()) and len(each["memory_usage"]) == 2
    _, levels, _ = asyncio.run(look(prom, "meshed", "free", metrics=("memory_usage", "cpu_usage")))
    assert levels == {"memory_usage": None, "cpu_usage": None}


def test_the_brief_looks_at_the_past_of_the_fullest_only(prom, monkeypatch):
    from backend.harness import casualties as C
    from backend.harness import forecast as F
    from sniffdog import brief_cli, kit

    size = {"memory": 1000, "cpu": 1}
    for i in range(50):
        prom.pod("big", f"app-{i}-5d4f8b7c9-x2x4z", **measured(400 + 10 * i, .1, size))
    prom.pod("big", "app-49-5d4f8b7c9-z7k2p", **measured(995, .1, size))  # the fuller of two pods counts
    prom.pod("big", "app-49-redis-0", **measured(999, .1, size))  # and no neighbour does
    prom.pod("big", "db-0", steady=[("kubelet_volume_stats_used_bytes", {"persistentvolumeclaim": "data-db-0"}, 90 * 2**30),
                                    ("kubelet_volume_stats_capacity_bytes", {"persistentvolumeclaim": "data-db-0"}, 100 * 2**30)], series=[], up=False)
    seen: list = []
    monkeypatch.setattr(F, "heading_for_trouble", lambda found, now: seen.extend(found) or [])
    monkeypatch.setattr(brief_cli, "MOST", 20)
    metrics = kit.Metrics(P.PromEndpoint(label="x", url=prom.url))
    monkeypatch.setattr(stores, "machines", lambda api: [])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", "")
    # volumes are looked at every full hour, and the store holds less than one: the hour that has begun, or the next one
    hour = prom.now - prom.now % 3600
    now = prom.now if prom.now - hour < W.BACK - 60 else hour + 3601
    brief_cli.forecast(metrics, ["big"], C.Evidence(), now if now <= prom.now + W.AHEAD else prom.now)
    memory = {s.name: max(v for v in s.values if v is not None) for s in seen if s.kind == "memory"}
    assert len(memory) == 20 and set(memory) == {"app-49-redis-0", *(f"app-{i}" for i in range(31, 50))}
    assert near(memory["app-49"], 995e6 / 1048576) and near(memory["app-48"], 880e6 / 1048576) and all(near(s.limit, 1e9 / 1048576) for s in seen if s.kind == "memory")
    if now <= prom.now + W.AHEAD:  # in the two minutes between, neither is there
        volume = next(s for s in seen if s.kind == "volume")
        assert volume.name == "data-db-0" and near(volume.limit, 100) and near(max(v for v in volume.values if v is not None), 90)
    metrics.close()


def test_a_prometheus_that_stands_still_has_no_now(tmp_path_factory):
    """Its last samples are four minutes old. It answers with them, as it does for five minutes, and a test must not believe it."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = W.Prometheus(tmp_path_factory.mktemp("still"), port)
    try:
        p.pod("still", "checkout-5d4f8b7c9-x2x4z", **measured(500, .5, {"memory": 1000, "cpu": 1}), until=240)
        time.sleep(1)

        async def test():
            source, entity = P.PrometheusMetricSource(p.url), "k8s/still/checkout"
            assert near(await source.read(entity, "memory_usage"), 50)
            source.read_alike([entity], {})
            assert await source.read(entity, "memory_usage") is None and await source.read_pods(entity, "memory_usage") == {}
            await source.aclose()
        asyncio.run(test())
    finally:
        p.stop()


# ── one store, two clusters ──────────────────────────────────────────────────

def parsed(prom, query: str) -> list | None:
    """The matchers of every selector, as Prometheus itself reads the query."""
    status, body = prom._call("GET", "/api/v1/parse_query?" + urllib.parse.urlencode({"query": query}))
    if status != 200:
        return None

    def selectors(node):
        if isinstance(node, dict):
            if node.get("type") in ("vectorSelector", "matrixSelector"):
                yield {(m["name"], m["value"]) for m in node.get("matchers") or []}
            for child in node.values():
                yield from selectors(child)
        elif isinstance(node, list):
            for child in node:
                yield from selectors(child)
    return list(selectors(json.loads(body)["data"]))


def test_every_query_is_limited_to_one_cluster(prom):
    queries = set(P.DEFAULT_QUERIES.values()) | set(P.TRAFFIC_QUERIES) | {" or ".join(F.first_question())}
    for family in KNOWN.values():
        ways = F.candidates(W.rows(family["bad"]), "checkout")
        written = {r["query"] for way in ways for r in way.queries().values()}
        queries |= written | {P.per_pod(q) for q in written} | ({" or ".join(F.second_question(ways))} if ways else set())
    assert len(queries) > 150
    for query in queries:
        limited = parsed(prom, stores.only(query, 'cluster="prod",location="eu"'))
        assert limited and len(limited) == len(parsed(prom, query)), query
        assert all({("cluster", "prod"), ("location", "eu")} <= matchers for matchers in limited), query


@pytest.mark.parametrize("ours,theirs,known_by", [
    ({"env": "prod"}, {"env": "dev"}, 20), ({}, {"cluster": "edge"}, 20), ({"kunde": "x"}, {"kunde": "y"}, None),
    ({"exported_node": "a1", "k8s_cluster": "x"}, {"exported_node": "b1", "k8s_cluster": "y"}, 20)])
def test_whose_part_of_a_real_store_is_this_clusters(tmp_path_factory, monkeypatch, ours, theirs, known_by):
    """The questions about machines, answered by Prometheus itself, and the errors of our checkout: 20 %, not mixed with theirs."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = W.Prometheus(tmp_path_factory.mktemp("clusters"), port)
    try:
        for labels, node, asked, pod in ((ours, "a1", BAD, "2b4c6"), (theirs, "b1", GOOD, "4d6f8")):
            shown = {k: v for k, v in labels.items() if k != "exported_node"}
            p.pod("shared", f"checkout-7d9c6b7f5-{pod}", text(APP(*asked)), speed=1 / 40, **shown)
            for i in range(1 if node == "a1" else 6):  # theirs has more machines than ours
                p.pod("kube-system", f"ksm-{node}-{i}", [], steady=[("kube_node_info", {"node": f"{node}{i or ''}", **labels}, 1.0)], up=not i, **shown)
        time.sleep(1)
        machines = stores.Machines(["a1"])
        machines.total = 1
        monkeypatch.setattr(stores, "machines", lambda api: machines)
        monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
        P.forget_prometheus()
        found = P.find_prometheus()
        value = asyncio.run(found.source().read("k8s/shared/checkout", "error_rate"))
        assert value is None if known_by is None else near(value, known_by, 0.06)
        assert (P.trouble(found) is None) == (known_by is not None)
    finally:
        p.stop()
        P.forget_prometheus()


def test_the_same_workload_in_two_clusters_is_not_added_up(prom, monkeypatch):
    for cluster, node, asked, pod in (("production", "ip-10-0-1-1.ec2.internal", BAD, "2b4c6"), ("staging", "ip-10-0-9-9.ec2.internal", GOOD, "4d6f8")):
        prom.pod("shared", f"checkout-7d9c6b7f5-{pod}", text(APP(*asked)), speed=1 / 40, cluster=cluster)
        prom.pod("kube-system", f"ksm-{cluster}", [("kube_node_info", {"node": node}, 1.0)], cluster=cluster)
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", prom.url)
    for machines, errors in ((["ip-10-0-1-1.ec2.internal"], 20), (["ip-10-0-9-9.ec2.internal"], 2), (["another"], None), ([], None)):
        P.forget_prometheus()
        monkeypatch.setattr(stores, "machines", lambda api, machines=machines: machines)
        found = P.find_prometheus()
        value = asyncio.run(found.source().read("k8s/shared/checkout", "error_rate"))
        assert value is None if errors is None else near(value, errors, 0.06)
        assert (P.trouble(found) is None) == (errors is not None)
    P.forget_prometheus()
