"""The brief on a cluster with thousands of containers: it asks for the past of the few that matter, never of all of them."""

import re

import httpx
import pytest

from backend.harness import casualties as C
from backend.harness import forecast as F
from sniffdog import brief_cli

NOW = 1798074000.0


class Cluster:
    """A Prometheus that knows some pods, and what it was asked. ``pods``: {name: (share of its limit, hours ago)}."""

    def __init__(self, pods: dict, volumes: int = 0):
        self.pods, self.volumes, self.asked, self.ranges = pods, volumes, [], []

    def tagged(self, query: str) -> list[tuple[dict, str]]:
        return [({"as": tag}, part) for part, tag in re.findall(r'label_replace\((.*?), "as", "(\d+)", "", ""\)(?= or |$)', query)]

    def query(self, query, at=None):
        self.asked.append(query)
        if "> 0.5" in query and "container_memory" in query:
            hours = round((NOW - at) / 3600)
            return [{"metric": {"namespace": "shop", "pod": pod, "container": "app"}, "value": [at, str(share)]}
                    for pod, (share, when) in self.pods.items() if when == hours and share > 0.5]
        if "> 0.5" in query:
            return [{"metric": {"namespace": "shop", "persistentvolumeclaim": f"data-{i}"}, "value": [at, "0.9"]} for i in range(self.volumes)]
        if "resource_requests" in query:
            return [{"metric": {"namespace": "shop", "pod": pod, "container": "app"}, "value": [at, str(8e9 if "memory" in query else 4)]} for pod in self.pods]
        return [{"metric": labels, "value": [at, "100"]} for labels, _ in self.tagged(query)]

    def range_all(self, query, start, end, step, timeout=60):
        self.ranges.append(query)
        return [(labels, [90.0] * F.CONTEXT) for labels, _ in self.tagged(query)]


@pytest.fixture
def series(monkeypatch):
    seen = []
    monkeypatch.setattr(F, "heading_for_trouble", lambda found, now: seen.extend(found) or [])
    return seen


def deployment(i: int) -> str:
    return f"app-{i}-5d4f8b7c9-x2x4z"


def test_only_the_fullest_have_their_past_looked_at(series):
    prom = Cluster({deployment(i): (0.51 + i / 10000, 0) for i in range(3000)}, volumes=200)
    brief_cli.forecast(prom, None, C.Evidence(), NOW)
    memory = [s for s in series if s.kind == "memory"]
    assert {s.name for s in memory} == {f"app-{i}" for i in range(2960, 3000)} and len(series) == 2 * brief_cli.MOST
    for query in prom.ranges:
        assert len(str(httpx.QueryParams({"query": query}))) <= 6000
        assert all('pod=~"app-' in part or 'persistentvolumeclaim="data-' in part for _, part in prom.tagged(query))  # never without a limit
    assert len(prom.ranges) < 12


def test_a_leak_that_has_just_restarted_is_not_missed(series):
    prom = Cluster({deployment(1): (0.9, 12), deployment(2): (0.9, 7), "db-0": (0.8, 0), "agent-x7k2p": (0.7, 0)})
    brief_cli.forecast(prom, ["shop"], C.Evidence(), NOW)
    assert {s.name for s in series} == {"app-1", "db-0", "agent"}  # high seven hours ago, and at no moment that is looked at
    assert all('namespace=~"shop"' in q for q in prom.asked if "> 0.5" in q)


def test_a_workloads_past_is_that_of_its_own_pods(series):
    prom = Cluster({"api-5d4f8b7c9-x2x4z": (0.6, 0), "api-redis-0": (0.9, 0), "api-agent-x7k2p": (0.8, 0), "api-migrate-28xk4": (0.7, 0)})
    brief_cli.forecast(prom, None, C.Evidence(), NOW)
    assert sorted(s.name for s in series) == ["api", "api-agent", "api-migrate", "api-redis-0"]
    own = next(p for _, p in prom.tagged(prom.ranges[0]) if re.fullmatch(re.search(r'pod=~"([^"]*)"', p)[1], "api-5d4f8b7c9-x2x4z"))
    pattern = re.search(r'pod=~"([^"]*)"', own)[1]
    assert not any(re.fullmatch(pattern, pod) for pod in ("api-redis-0", "api-agent-x7k2p", "api-migrate-28xk4", "api-migrate-abcde"))


def test_savings_ask_for_a_week_of_those_that_reserve_most():
    names = [deployment(i) for i in range(3000)]
    prom = Cluster({n: (0.1, 0) for n in names})
    ev = C.Evidence(deployments=[{"metadata": {"namespace": "shop", "name": f"app-{i}"}} for i in range(3000)])
    found = brief_cli.savings(prom, None, ev, NOW)
    week = [q for q in prom.asked if "[7d" in q]
    assert found["count"] == 2 * brief_cli.MOST and found["total"] > 0
    assert week and all('pod=~"app-' in part for q in week for _, part in prom.tagged(q)) and max(len(str(httpx.QueryParams({"query": q}))) for q in week) <= 6000


def test_a_database_is_a_workload_too():
    """Only the Deployments used to be counted, wherever there were any."""
    from types import SimpleNamespace

    from sniffdog.brief_cli import _how_many

    def pod(ns, name, kind, owner):
        return {"metadata": {"namespace": ns, "name": name, "ownerReferences": [{"kind": kind, "name": owner, "controller": True}] if kind else []}}

    ev = SimpleNamespace(replicasets=[], deployments=[{"metadata": {"namespace": "shop", "name": "web"}}, {"metadata": {"namespace": "shop", "name": "asleep"}}],
                         pods=[pod("shop", "web-7c9d8f6b5-aaaaa", "ReplicaSet", "web-7c9d8f6b5"), pod("shop", "db-0", "StatefulSet", "db"), pod("shop", "db-1", "StatefulSet", "db"),
                               pod("pay", "db-0", "StatefulSet", "db"), pod("shop", "nightly-28391-x", "Job", "nightly-28391"), pod("shop", "once-x", "Job", "once"),
                               pod("shop", "debug", "", "")])
    assert _how_many(ev) == 6  # web, asleep, two databases, the nightly job, a pod of its own; not the job that ran once
