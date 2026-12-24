"""Live telemetry from Prometheus, so contracts are judged on the metrics SREs already trust.

Entities that come from Kubernetes alerts are addressed as ``k8s/<namespace>/<deployment>``, the other kinds of
workload as ``k8s/<namespace>/statefulset/<name>`` or ``.../daemonset/<name>``, and particular pods as
``k8s/<namespace>/pods/<name>,<name>``. Each Sniffdog metric name maps to a PromQL template; ``$namespace`` and
``$deployment`` are substituted (label-escaped) before querying, and ``$deployment-[a-z0-9]+-[a-z0-9]+`` becomes the exact
pattern for the pods of this very workload, whatever its kind. The defaults target what kube-prometheus-stack
ships (cAdvisor + kube-state-metrics + kubelet). Errors, latency and traffic come from the app or a
mesh around it: ``families`` finds out under which names, once per workload, and writes the queries.
A JSON file (``SNIFFDOG_PROM_QUERIES``) overrides or extends all of them.

Nobody should have to port-forward or paste a URL to be measured: when no URL is configured,
``find_prometheus`` looks for the Prometheus service in the cluster and reads it through the API
server's service proxy with the kubeconfig's own credentials.

No result and NaN are *no data* (``None``), never a stable value. What counts as "now" is Prometheus' to say: it answers with the
last sample of each series, for up to five minutes. A scrape that fails ends its series at once, so a broken scrape cannot
"confirm" a fix. A Prometheus that itself stands still would go on answering with what it knew, so while a test is running it is
asked how old the newest thing it has is: older than ``max_age``, and there is no data. The same goes for an old answer out of a
cache.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

import httpx

from . import families, kinds, spread as _spread, stores

logger = logging.getLogger(__name__)

K8S_PREFIX = "k8s/"
LOOK_AGAIN = 10.0  # seconds after which it is asked again whether anything new comes in

_DEPLOYMENT_PODS = families.PODS
_POD = f'namespace="$namespace",pod=~"{_DEPLOYMENT_PODS}"'
PODS = "pods"  # an entity that is a list of pods, not a workload
_CTR = _POD + ',container!="",container!="POD"'


def _of_the_limit(used: str, resource: str) -> str:
    """In percent of the limit, by the containers that have one: a sidecar without a limit is not measured against the app's, and a
    limit that nothing uses (a container that ended) is no room to spare."""
    limit, same = f'kube_pod_container_resource_limits{{{_POD},resource="{resource}"}}', "and on (namespace, pod, container)"
    return f"100 * sum({used} {same} {limit}) / sum({limit} {same} {used})"


DEFAULT_QUERIES: dict[str, str] = {
    # memory as % of the limit: the number OOM fixes are judged on
    "memory_usage": _of_the_limit(f"container_memory_working_set_bytes{{{_CTR}}}", "memory"),
    "memory_working_set": f"sum(container_memory_working_set_bytes{{{_CTR}}}) / 1048576",
    "cpu_usage": _of_the_limit(f"rate(container_cpu_usage_seconds_total{{{_CTR}}}[2m])", "cpu"),
    "cpu_throttled_pct": (f"100 * sum(rate(container_cpu_cfs_throttled_periods_total{{{_CTR}}}[5m]))"
                          f" / sum(rate(container_cpu_cfs_periods_total{{{_CTR}}}[5m]))"),
    "restart_count": f"sum(increase(kube_pod_container_status_restarts_total{{{_POD}}}[10m]))",
    "readiness_failures": f"sum(1 - kube_pod_status_ready{{{_POD},condition=\"true\"}})",
    "available_replicas": 'kube_deployment_status_replicas_available{namespace="$namespace",deployment="$deployment"}',
    # most client libraries create the 5xx series with the first error: until then the rate is 0, not unknown
    "error_rate": (f"100 * (sum(rate(http_requests_total{{{_POD},code=~\"5..\"}}[2m]))"
                   f" or 0 * sum(rate(http_requests_total{{{_POD}}}[2m])))"
                   f" / sum(rate(http_requests_total{{{_POD}}}[2m]))"),
    "requests_per_second": f"sum(rate(http_requests_total{{{_POD}}}[2m]))",
    "p99_latency": (f"1000 * histogram_quantile(0.99, sum by (le) "
                    f"(rate(http_request_duration_seconds_bucket{{{_POD}}}[2m])))"),
}


# where a workload of another kind counts its available pods
_AVAILABLE = {kinds.STATEFULSET: 'kube_statefulset_status_replicas_available{namespace="$namespace",statefulset="$deployment"}',
              kinds.DAEMONSET: 'kube_daemonset_status_number_available{namespace="$namespace",daemonset="$deployment"}'}

# What a pod is sent, for telling an uneven share of traffic from an effect: requests when something counts them (these are
# the default name's; ``families`` knows the others), else the bytes it receives, which cAdvisor reports for every pod.
TRAFFIC_QUERIES = (f"sum by (pod) (rate(http_requests_total{{{_POD}}}[2m]))",
                   f"sum by (pod) (rate(container_network_receive_bytes_total{{{_POD}}}[2m]))")
_USUAL = {"error_rate": ("http_requests_total", DEFAULT_QUERIES["error_rate"]), "p99_latency": ("http_request_duration_seconds", DEFAULT_QUERIES["p99_latency"]),
          "requests_per_second": ("http_requests_total", DEFAULT_QUERIES["requests_per_second"]), families.TRAFFIC: ("http_requests_total", TRAFFIC_QUERIES[0])}
_STARTED = f"max by (pod) (kube_pod_created{{{_POD}}})"
STARTS_DAYS = 14  # how far back releases are looked for; Prometheus keeps 15 days unless told otherwise
STARTS_COUNT, STARTS_GAP = 6, 120.0  # so many of the latest groups of pods that started together, this close
DRIFT_DAYS = 2  # how many steps from one day to the next are looked at


_POD_LABELS = tuple(dict.fromkeys(pod for pod, _ in families.WHERE))
_NAMES_PODS = re.compile(rf'\b({"|".join(_POD_LABELS)})\s*=~?\s*"')


def per_pod(template: str) -> str | None:
    """The same query, answered once per pod; None when the template does not pick pods out by name.

    ``sum(x)`` becomes ``sum by (pod) (x)``, with the label this template calls the pod by; a grouping it already has is
    kept. Both sides of a division keep the pod label, so Prometheus divides pod by pod."""
    named = _NAMES_PODS.search(template)
    if named is None:
        return None
    pod = named.group(1)
    grouped = re.sub(r"\bby\s*\(([^)]*)\)", lambda m: "by (" + ", ".join(
        dict.fromkeys([*(x.strip() for x in m.group(1).split(",") if x.strip()), pod])) + ")", template)
    return re.sub(r"\b(sum|avg|max|min|count)\s*\(", rf"\1 by ({pod}) (", grouped)


_PATTERN = re.compile(r'''[=!]~\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)''')


def _pod_of(labels: dict) -> str:
    return next((labels[name] for name in _POD_LABELS if labels.get(name)), "")


def k8s_entity_id(namespace: str, deployment: str) -> str:
    return f"{K8S_PREFIX}{namespace}/{deployment}"


def query_for(template: str, namespace: str, target: str) -> str:
    """A query template, for this workload: its pods are found by the way its kind names them."""
    kind, name = kinds.split(target)
    if kind != kinds.DEPLOYMENT and template == DEFAULT_QUERIES["available_replicas"]:
        template = _AVAILABLE[kind]
    template = template.replace(_DEPLOYMENT_PODS, _label_value(kinds.pod_names(target)))
    # in a pattern somebody wrote, the dot of "my.app" is a dot, and not any character
    template = _PATTERN.sub(lambda m: m[0].replace("$deployment", _label_value(name.replace(".", "[.]"))), template)
    return template.replace("$namespace", _label_value(namespace)).replace("$deployment", _label_value(name))


def pods_entity(namespace: str, pods: list[str]) -> str:
    """An entity that is exactly these pods."""
    return f"{K8S_PREFIX}{namespace}/{PODS}/{','.join(pods)}"


def parse_k8s_entity(entity_id: str) -> tuple[str, str] | None:
    """(namespace, workload), the workload as it is written down everywhere: "checkout", "statefulset/db". None for
    anything else, a list of pods included."""
    if not entity_id.startswith(K8S_PREFIX):
        return None
    namespace, _, workload = entity_id[len(K8S_PREFIX):].partition("/")
    return (namespace, workload) if namespace and kinds.is_target(workload) else None


def _pods_in(entity_id: str) -> tuple[str, list[str]] | None:
    parts = entity_id[len(K8S_PREFIX):].split("/") if entity_id.startswith(K8S_PREFIX) else []
    if len(parts) != 3 or parts[1] != PODS:
        return None
    return parts[0], [p for p in parts[2].split(",") if p]


def in_kubernetes(entity_id: str) -> bool:
    return parse_k8s_entity(entity_id) is not None or _pods_in(entity_id) is not None


def _label_value(v: str) -> str:
    # PromQL string literal escaping; regex metacharacters are irrelevant for DNS-1123 names,
    # which is all parse_k8s_entity ever yields from validated alerts.
    return v.replace("\\", "\\\\").replace('"', '\\"')


def load_queries(path: str | None = None) -> dict[str, str]:
    """The queries by metric. What SNIFFDOG_PROM_QUERIES says goes first; where it only names a metric instead of writing a
    query, ``families`` writes it."""
    if path:
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    else:
        entries = families.written()
    return {**DEFAULT_QUERIES, **{str(k): v for k, v in entries.items() if isinstance(v, str) and not families.is_name(v)}}


def ahead(response: httpx.Response) -> float:
    """How many seconds this machine's clock is ahead of the server that sent this. A laptop a few minutes ahead must not take
    every reading for an old one."""
    from email.utils import parsedate_to_datetime

    try:
        off = time.time() - parsedate_to_datetime(response.headers["date"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return 0.0
    return off if abs(off) > 5 else 0.0  # less is the way here, and whole seconds


LONGEST = 6000  # characters of a query in an address: nginx, which stands before many a Prometheus, takes 8 KB for the whole line


def _length(query: str) -> int:
    return len(str(httpx.QueryParams({"query": query})))


def fitting(parts: list[str]) -> list[str]:
    """These queries as a few, each of which fits into an address: what they find together is what each would find by itself, as long
    as their results carry different labels."""
    out: list[str] = []
    for part in parts:
        if out and _length(f"{out[-1]} or {part}") <= LONGEST:
            out[-1] += f" or {part}"
        else:
            out.append(part)
    return out


def why_no_answer(exc: Exception) -> tuple[str, str]:
    """(why a question got no answer, what to do), for a person."""
    if isinstance(exc, httpx.TimeoutException):
        return "Prometheus did not answer in time", "Try again. If it stays like this, see what keeps it busy"
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            said = str(exc.response.json()["error"])
        except (ValueError, KeyError, TypeError):
            said = ""
        said = f": {' '.join(said.split())[:160]}" if said else ""
        return f"Prometheus answered with an error (HTTP {exc.response.status_code}{said})", "`sniffdog doctor` checks the way to it, and its own log says more"
    if isinstance(exc, httpx.HTTPError):
        return f"Prometheus can't be reached ({type(exc).__name__})", "Check that it is running, and your VPN"
    return f"Prometheus refuses the question: {' '.join(str(exc).split())[:160]}", "`sniffdog doctor` checks the way to it, and its own log says more"


def _own_headers() -> dict[str, str]:
    """What is sent with every query: a bearer token (SNIFFDOG_PROMETHEUS_TOKEN), and other headers, such as the tenant that
    Mimir, Cortex and Thanos ask for (SNIFFDOG_PROMETHEUS_HEADERS="X-Scope-OrgID=team-a", several with commas between)."""
    token = os.getenv("SNIFFDOG_PROMETHEUS_TOKEN")
    return {**({"Authorization": f"Bearer {token}"} if token else {}), **headers_from(os.getenv("SNIFFDOG_PROMETHEUS_HEADERS", ""))}


def headers_from(text: str) -> dict[str, str]:
    """``X-Scope-OrgID=team-a,Other=b`` as headers."""
    return {k.strip(): v.strip() for k, _, v in (p.partition("=") for p in text.split(",")) if k.strip()}


class PrometheusMetricSource:
    """``MetricSource`` over the Prometheus HTTP API (instant queries)."""

    def __init__(
        self,
        url: str,
        *,
        queries: Mapping[str, str] | None = None,
        max_age_seconds: float = 120.0,
        timeout: float = 10.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        auth: httpx.Auth | None = None,
        verify: Any = True,
        posts: bool = True,
        at: str = "",
    ) -> None:
        """``posts``: whether a long question may be a POST. Through the API server it may not: that takes another right. ``at``:
        what this place is called."""
        self.at, self._elsewhere = at, set()  # entities whose test began with the numbers of another place
        self._queries, self._posts = dict(queries or DEFAULT_QUERIES), posts
        self._max_age = max_age_seconds
        self._ahead = 0.0  # seconds this machine's clock is ahead of the server's, as of its last answer
        self._found: dict[str, tuple[float, families.Found]] = {}  # entity -> (until, how its requests can be read)
        self._alike: dict[str, dict[str, dict]] = {}  # entity -> how it is read during a test, chosen before it
        self._no_way: tuple[str, str] | None = None  # (what stands between us and these metrics, what to do), as of the last answer
        self._new: tuple[float, float] = (float("-inf"), 0.0)  # (when that was asked, the age of the newest sample then)
        self._failed: tuple[str, str] | None = None  # (why the last question got no answer, what to do); None when it got one
        self._client_args = dict(base_url=stores.address(url).rstrip("/"), timeout=timeout,
                                 headers=dict(headers or {}), transport=transport, auth=auth, verify=verify)
        self._client = httpx.AsyncClient(**self._client_args)

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client.is_closed:  # the harness may be restarted after aclose()
            self._client = httpx.AsyncClient(**self._client_args)
        return self._client

    @classmethod
    def from_env(cls) -> "PrometheusMetricSource | None":
        found = _configured()
        return found.source() if found else None

    def query_for(self, entity_id: str, metric: str) -> str | None:
        """The query as far as it is known without asking; ``query`` asks first where it depends on the app."""
        written = self._queries.get(metric)
        if self._by_app(metric) and (kept := self._kept(entity_id)) is not None:
            written = kept[metric]["query"] if metric in kept else None if kept or self._pinned(entity_id) is not None else written
        return self._fill(entity_id, written)

    async def query(self, entity_id: str, metric: str) -> str | None:
        """The query that reads this metric of this workload."""
        return self._fill(entity_id, await self._template(entity_id, metric))

    # ── errors, latency and traffic: under the names this workload has them ──

    def _by_app(self, metric: str) -> bool:
        """Whether its name depends on the app, and nobody has written a query for it."""
        return metric == families.TRAFFIC or metric in families.METRICS and self._queries.get(metric) == DEFAULT_QUERIES[metric]

    def _kept(self, entity_id: str) -> dict[str, dict] | None:
        """How this entity is read as far as that is settled: for a test, or since it was asked last."""
        if (pinned := self._pinned(entity_id)) is not None:
            return pinned
        until, found = self._found.get(entity_id) or (0.0, None)
        return found.readings if found is not None and until > time.monotonic() else None

    def _pinned(self, entity_id: str) -> dict[str, dict] | None:
        """How the test that is running reads this entity, {} when it found no way; None when there is no test about it. A side of a
        test never looks for a way of its own: two sides that are read differently can't be compared."""
        if entity_id in self._alike:
            return self._alike[entity_id]
        if listed := _pods_in(entity_id):  # a few pods of a workload are read like the workload
            for other, readings in self._alike.items():
                found = parse_k8s_entity(other)
                if found and listed[1] and found[0] == listed[0] and re.fullmatch(kinds.pod_names(found[1]), listed[1][0]):
                    return readings
        return None

    async def found(self, entity_id: str) -> families.Found | None:
        """How the requests of this workload can be read; None when that could not be asked. Asked again after ten minutes, and
        after one where nothing was there."""
        until, known = self._found.get(entity_id) or (0.0, None)
        if known is not None and until > time.monotonic():
            return known
        own, about = families.named(families.written()), f"{entity_id}/request metrics"
        if self._fill(entity_id, families.PODS) is None:
            return None
        rows = await self._all_of(entity_id, families.first_question(own), about)
        if rows is None:  # some services take no pattern for a metric's name, but list the names they have
            names = await self._answer("/api/v1/label/__name__/values", {}, about)
            there = families.known_names([str(n) for n in names or []], own)
            rows = await self._all_of(entity_id, families.by_exact_names(there), about) if there else None
        if rows is None or rows and not any(r.get("metric") for r in rows):
            return None
        target = parse_k8s_entity(entity_id)
        workload = kinds.plain(target[1]) if target else ""
        ways = families.candidates(rows, workload, own)
        rates = await self._all_of(entity_id, families.second_question(ways), about) if ways else []
        out = families.choose(rows, rates or [], ways, workload)
        self._found[entity_id] = (time.monotonic() + (600 if out.readings else 60), out)
        return out

    async def _template(self, entity_id: str, metric: str) -> str | None:
        written = self._queries.get(metric)
        if not self._by_app(metric):
            return written
        if (pinned := self._pinned(entity_id)) is not None:
            return pinned[metric]["query"] if metric in pinned else None
        found = await self.found(entity_id)
        if found is None or not found.readings:
            return written
        # its requests are counted, but not this about them: the usual query would find "no errors" where nobody writes them down
        return found.readings[metric]["query"] if metric in found.readings else None

    async def reading(self, entity_id: str, metrics) -> dict[str, dict]:
        """How each of these metrics is read for this workload, for whoever keeps it with a test: {metric: {"from", "query"}}.
        Only those whose names depend on the app, and how much each pod is sent."""
        wanted = [m for m in metrics if m in families.METRICS]
        found = await self.found(entity_id)
        out = {m: found.readings[m] for m in (*wanted, families.TRAFFIC) if found and self._by_app(m) and m in found.readings}
        if found is None or not found.readings:  # that could not be found out: then the usual names, if this workload has them
            for metric, (name, query) in _USUAL.items():
                if metric in (*wanted, families.TRAFFIC) and self._by_app(metric) and await self._ask(
                        "/api/v1/query", {"query": self._fill(entity_id, query)}, f"{entity_id}/{metric}"):
                    out[metric] = {"from": name, "query": query}
        return {**out, **{m: {"from": "your own query", "query": self._queries[m]} for m in wanted if not self._by_app(m)}}

    def read_alike(self, entities: list[str], readings: dict[str, dict] | None, began_at: str = "") -> None:
        """From now on these are read this way, whatever else their pods have: both sides of a test, and the workload. What is not
        in ``readings`` has no number for any of them. ``None``: the test is over. ``began_at``: where the numbers of this test come
        from; when that is not here, there are none, as two places are not compared."""
        for entity in entities:
            (self._elsewhere.add if readings is not None and began_at and self.at and began_at != self.at else self._elsewhere.discard)(entity)
            if readings is None:
                self._alike.pop(entity, None)
            else:
                self._alike[entity] = readings

    async def _stands_still(self, entity_id: str) -> bool:
        """Whether nothing new has come in for longer than ``max_age``, asked for what a test is running on. By the server's own
        clock; a store that can't say it is taken at its word. A test that began with the numbers of another place has none here."""
        if self._pinned(entity_id) is None:
            return False
        if self._elsewhere and any(entity_id == e or self._pinned(entity_id) is self._alike.get(e) for e in self._elsewhere):
            return True
        asked, age = self._new
        if asked < time.monotonic() - LOOK_AGAIN:
            rows = await self._ask("/api/v1/query", {"query": "time() - max(timestamp(up))"}, "the age of the newest sample")
            age = float(rows[0]["value"][1]) if rows else 0.0
            if age > self._max_age:
                logger.warning("prometheus has nothing newer than %.0f minutes: no data until that changes", age / 60)
            self._new = (time.monotonic(), age)
        return age > self._max_age

    def ends(self, entity_id: str, metric: str) -> float:
        """The highest value this metric can show here, as its histogram ends there; 0 when there is no such end."""
        return float(((self._kept(entity_id) or {}).get(metric) or {}).get("ends") or 0.0)

    async def lacks(self, entity_id: str, metric: str) -> tuple[str, str] | None:
        """(why this metric has no data here, the one next step); None when that is not known. It is asked for once more, so that what
        is said is so: a question that got no answer is not a workload that nobody uses."""
        if self._no_way is not None:
            return self._no_way
        if query := await self.query(entity_id, metric):
            rows = await self._answer("/api/v1/query", {"query": query}, f"{entity_id}/{metric}")
            if rows is None:
                return self._failed
            if rows and not math.isnan(float(rows[0]["value"][1])):
                return None  # by now there is a number
        if metric not in families.METRICS:
            return None
        if not self._by_app(metric):
            return ("your own query for it (SNIFFDOG_PROM_QUERIES) returns nothing", "Try it in Prometheus with the names of this workload")
        found = await self.found(entity_id)
        if found is None:
            return self._failed
        if metric not in found.readings:
            return found.lacks.get(metric)
        name, sent = found.readings[metric]["from"], await self.read(entity_id, "requests_per_second")
        if sent == 0:
            return (f"it is counted ({name}), but nobody has sent it a request in the last minutes", "Test when it is used, or send it some requests")
        if sent is None:
            return self._failed or (f"it is counted ({name}), but Prometheus has had nothing about it for the last minutes",
                                    "See in Prometheus, under Targets, whether these pods are still scraped")
        return None

    def _fill(self, entity_id: str, template: str | None) -> str | None:
        if not template:
            return None
        if listed := _pods_in(entity_id):
            ns, pods = listed
            if not pods or _DEPLOYMENT_PODS not in template:
                return None  # asked about a few pods, and this can only be read for a whole workload
            exactly = "|".join(p.replace(".", "[.]") for p in pods)
            return template.replace(_DEPLOYMENT_PODS, _label_value(exactly)).replace("$namespace", _label_value(ns))
        found = parse_k8s_entity(entity_id)
        return query_for(template, *found) if found else None

    async def _ask(self, path: str, params: dict, about: str) -> list[dict]:
        return await self._answer(path, params, about) or []

    async def _all_of(self, entity_id: str, parts: list[str], about: str) -> list[dict] | None:
        """The rows of a question in parts: in one where that is short, or where the store takes a long one (POST), else as many parts at
        a time as fit into an address."""
        filled = [self._fill(entity_id, p) or "" for p in parts]
        whole = " or ".join(filled)
        if _length(whole) <= LONGEST:
            return await self._answer("/api/v1/query", {"query": whole}, about)
        if self._posts:
            rows = await self._answer("/api/v1/query", {"query": whole}, about, post=True)
            if rows is not None or self._posts:
                return rows
        out: list[dict] = []
        for some in fitting(filled):
            rows = await self._answer("/api/v1/query", {"query": some}, about)
            if rows is None:
                return None
            out += rows
        return out

    async def _answer(self, path: str, params: dict, about: str, post: bool = False) -> list | None:
        """What was asked for, or None when the server did not answer it."""
        try:
            r = await (self.client.post(path, data=params) if post else self.client.get(path, params=params))
            if post and r.status_code in (403, 404, 405, 501):  # none is taken here
                self._posts = False
                return None
            r.raise_for_status()
            body = r.json()
            if body.get("status") != "success":
                raise ValueError(str(body.get("error") or "no reason given"))
            self._ahead, self._no_way, self._failed = ahead(r), None, None
        except stores.NoWay as no:  # it is the same for every question, so it is said once
            if self._no_way is None:
                logger.warning("no metrics: %s %s", no.problem, no.fix)
            self._no_way = self._failed = no.problem.rstrip("."), no.fix.rstrip(".")
            return None
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            logger.warning("prometheus query failed for %s: %s", about, e)
            self._failed = why_no_answer(e)
            return None
        data = body.get("data")
        return data if isinstance(data, list) else (data or {}).get("result") or []

    async def _by_pod(self, query: str | None, about: str, at: float | None = None) -> dict[str, float]:
        """{pod: value} of a query grouped by pod. A pod that answers twice is left out: it can't be told which is it."""
        if query is None:
            return {}
        params = {"query": query} if at is None else {"query": query, "time": f"{at:.0f}"}
        out: dict[str, float] = {}
        twice = set()
        rows = await self._ask("/api/v1/query", params, about)
        now = time.time() - self._ahead
        for row in rows:
            pod = _pod_of(row.get("metric") or {})
            ts, raw = row.get("value") or (0, "NaN")
            value = float(raw)
            if not pod or math.isnan(value) or math.isinf(value) or (at is None and now - float(ts) > self._max_age):
                continue
            if pod in out:
                twice.add(pod)
            out[pod] = value
        return {p: v for p, v in out.items() if p not in twice}

    async def read_pods(self, entity_id: str, metric: str) -> dict[str, float]:
        """The metric of each pod by itself; empty when it can't be read that way."""
        if await self._stands_still(entity_id):
            return {}
        template = await self._template(entity_id, metric)
        return await self._by_pod(self._fill(entity_id, per_pod(template) if template else None), f"{entity_id}/{metric}")

    async def read_pods_ago(self, entity_id: str, metric: str, ago: float) -> dict[str, float]:
        """The metric of each pod so many seconds ago; without the pods, or the days, that are not kept any more."""
        template = await self._template(entity_id, metric)
        return await self._by_pod(self._fill(entity_id, per_pod(template) if template else None),
                                  f"{entity_id}/{metric} {ago:.0f}s ago", at=time.time() - ago)

    async def read_traffic(self, entity_id: str) -> dict[str, float]:
        """How much each pod is sent: requests, or bytes received when requests are not counted."""
        if await self._stands_still(entity_id):
            return {}
        pinned = self._pinned(entity_id)
        found = await self.found(entity_id) if pinned is None else None
        counted = (pinned if pinned is not None else found.readings if found is not None else {}).get(families.TRAFFIC)
        ways = [counted["query"], TRAFFIC_QUERIES[-1]] if counted else list(TRAFFIC_QUERIES)
        if pinned is not None:  # requests on one side and bytes on the other are no comparison
            ways = ways[:1] if counted else ways[-1:]
        for template in ways:
            if sent := await self._by_pod(self._fill(entity_id, template), f"{entity_id}/traffic"):
                return sent
        return {}

    async def known_spread(self, entity_id: str, metric: str, *, warmup: float = 60.0,
                           window: float = 300.0) -> _spread.Spread | None:
        """How much this workload's pods differ by themselves.

        Best learned from pods that started together the last times it was released, read at the same young age a
        test's copies will have. Without such a time (one pod, no history), from the pods running now."""
        template = await self._template(entity_id, metric)
        each = self._fill(entity_id, per_pod(template) if template else None)
        if each is None:
            return None
        now, about = time.time(), f"{entity_id}/{metric} by pod"
        rows = await self._ask("/api/v1/query_range", {
            "query": self._fill(entity_id, _STARTED), "start": f"{now - STARTS_DAYS * 86400:.0f}",
            "end": f"{now:.0f}", "step": "1800"}, about)
        started = sorted((float(row["values"][-1][1]), row["metric"]["pod"]) for row in rows
                         if row.get("values") and (row.get("metric") or {}).get("pod"))
        groups: list[list[tuple[float, str]]] = []
        for at, pod in started:
            if groups and at - groups[-1][-1][0] <= STARTS_GAP:
                groups[-1].append((at, pod))
            else:
                groups.append([(at, pod)])
        moments = []
        ready = [g for g in groups if len(g) > 1 and g[-1][0] + warmup + window < now]
        for group in ready[-STARTS_COUNT:]:
            read = await self._by_pod(f"avg_over_time(({each})[{window:.0f}s:30s])", about,
                                      at=group[-1][0] + warmup + window)
            moments.append({pod: read[pod] for _, pod in group if pod in read})
        found = _spread.learn(moments)
        if found is None:
            found = _spread.learn([await self._by_pod(f"avg_over_time(({each})[{window:.0f}s:30s])", about)])
            # pods that have been up for days differ more, and otherwise, than fresh ones: a hint, not a measurement
            found = found and _spread.Spread(found.cv, min(found.df, _spread.UNKNOWN_DF), found.pods)
        return found

    async def read_levels(self, entity_id: str, metric: str, *, window: float = 600.0) -> dict[str, float]:
        """What each pod read on average over the last ``window`` seconds: its own past, before a change."""
        template = await self._template(entity_id, metric)
        each = self._fill(entity_id, per_pod(template) if template else None)
        return await self._by_pod(f"avg_over_time(({each})[{window:.0f}s:30s])" if each else None,
                                  f"{entity_id}/{metric} so far")

    async def known_drift(self, entity_id: str, metric: str, *, window: float = 600.0) -> _spread.Spread | None:
        """How far this workload's pods moved apart by themselves from one day to the next, each against itself. For
        pods that keep their names (a StatefulSet's, and a DaemonSet's until something restarts them)."""
        template = await self._template(entity_id, metric)
        each = self._fill(entity_id, per_pod(template) if template else None)
        if each is None:
            return None
        now, about = time.time(), f"{entity_id}/{metric} day by day"
        days = [await self._by_pod(f"avg_over_time(({each})[{window:.0f}s:30s])", about, at=now - d * 86400)
                for d in range(DRIFT_DAYS + 1)]
        return _spread.learn([{pod: day[pod] / before[pod] for pod in day if before.get(pod)}
                              for day, before in zip(days, days[1:])])

    async def read(self, entity_id: str, metric: str) -> float | None:
        q = await self.query(entity_id, metric)
        if q is None or await self._stands_still(entity_id):
            return None
        result = await self._ask("/api/v1/query", {"query": q}, f"{entity_id}/{metric}")
        if len(result) != 1:  # empty = no data; several series = the template is ambiguous
            if len(result) > 1:
                logger.warning("prometheus returned %d series for %s; aggregate the template", len(result), metric)
            return None
        ts, raw = result[0]["value"]
        value = float(raw)
        if math.isnan(value) or math.isinf(value) or time.time() - self._ahead - float(ts) > self._max_age:
            return None
        return value

    async def alist_metrics(self, entity_id: str) -> list[str] | None:
        """Metrics that currently return data for the entity: the model may only use these."""
        if not in_kubernetes(entity_id):
            return None
        found = []
        for metric in self._queries:
            if await self.read(entity_id, metric) is not None:
                found.append(metric)
        return found

    async def aclose(self) -> None:
        await self._client.aclose()


class RoutingMetricSource:
    """Kubernetes entities read from Prometheus; everything else from the fallback source."""

    def __init__(self, prometheus: PrometheusMetricSource, fallback) -> None:
        self.prometheus = prometheus
        self.fallback = fallback

    @property
    def at(self) -> str:
        return getattr(self.prometheus, "at", "")

    async def read(self, entity_id: str, metric: str) -> float | None:
        if in_kubernetes(entity_id):
            return await self.prometheus.read(entity_id, metric)
        return await self.fallback.read(entity_id, metric)

    async def read_pods(self, entity_id: str, metric: str) -> dict[str, float]:
        return await self.prometheus.read_pods(entity_id, metric) if in_kubernetes(entity_id) else {}

    async def read_pods_ago(self, entity_id: str, metric: str, ago: float) -> dict[str, float]:
        return await self.prometheus.read_pods_ago(entity_id, metric, ago) if in_kubernetes(entity_id) else {}

    async def read_traffic(self, entity_id: str) -> dict[str, float]:
        return await self.prometheus.read_traffic(entity_id) if in_kubernetes(entity_id) else {}

    async def read_levels(self, entity_id: str, metric: str, **kw) -> dict[str, float]:
        return await self.prometheus.read_levels(entity_id, metric, **kw) if in_kubernetes(entity_id) else {}

    async def known_spread(self, entity_id: str, metric: str, **kw) -> _spread.Spread | None:
        return await self.prometheus.known_spread(entity_id, metric, **kw) if in_kubernetes(entity_id) else None

    async def known_drift(self, entity_id: str, metric: str, **kw) -> _spread.Spread | None:
        return await self.prometheus.known_drift(entity_id, metric, **kw) if in_kubernetes(entity_id) else None

    async def reading(self, entity_id: str, metrics) -> dict[str, dict]:
        return await self.prometheus.reading(entity_id, metrics) if in_kubernetes(entity_id) else {}

    def read_alike(self, entities: list[str], readings: dict[str, dict] | None, began_at: str = "") -> None:
        self.prometheus.read_alike(entities, readings, began_at)

    def ends(self, entity_id: str, metric: str) -> float:
        return self.prometheus.ends(entity_id, metric)

    async def lacks(self, entity_id: str, metric: str) -> tuple[str, str] | None:
        return await self.prometheus.lacks(entity_id, metric) if in_kubernetes(entity_id) else None

    async def alist_metrics(self, entity_id: str) -> list[str] | None:
        if in_kubernetes(entity_id):
            return await self.prometheus.alist_metrics(entity_id)
        lister = getattr(self.fallback, "list_metrics", None)
        return lister(entity_id) if lister else None

    async def aclose(self) -> None:
        await self.prometheus.aclose()


# ── finding Prometheus without being told where it is ────────────────────────

@dataclass(frozen=True)
class PromService:
    namespace: str
    name: str
    port: int | str
    path: str = ""  # what comes before /api/v1 there; of OpenShift's own, its address
    kind: str = "Prometheus"

    @property
    def where(self) -> str:
        return f"{self.namespace}/{self.name}"

    @property
    def proxy_path(self) -> str:
        return f"/api/v1/namespaces/{self.namespace}/services/{self.name}:{self.port}/proxy"


class KubeProxyTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """HTTP to a service inside the cluster, carried by the Kubernetes client through the API server's
    service proxy: the kubeconfig's certificates, tokens and login helpers apply, and nothing needs a
    port-forward or an ingress."""

    def __init__(self, api, service: PromService, timeout: float = 10.0, headers: dict | None = None) -> None:
        # the API server keeps an Authorization header to itself, so a token can't be sent this way
        self.headers = {k: v for k, v in (headers or {}).items() if k.lower() != "authorization"}
        self.api, self.service, self.timeout = api, service, timeout

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        from . import kube

        try:
            got: dict[str, str] = {}
            status, data = kube.request(self.api, request.method, self.service.proxy_path + request.url.path, headers_to=got,
                                        params=list(request.url.params.multi_items()), timeout=self.timeout, more_headers=self.headers)
        except Exception as exc:  # noqa: BLE001 - the cluster did not answer at all
            raise httpx.ConnectError(str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                                     request=request) from exc
        return httpx.Response(status, content=data, request=request, headers={k: v for k, v in got.items() if k in ("location", "date")})

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await asyncio.to_thread(self.handle_request, request)


@dataclass
class PromEndpoint:
    """Where Prometheus is, and a way to read it: a URL someone configured, or a service found in the cluster."""

    label: str  # shown to people
    url: str = ""
    service: PromService | None = None
    api: Any = None
    headers: dict = field(default_factory=dict, repr=False)  # there may be a token in them

    def __post_init__(self) -> None:  # whoever makes one: a login in the address is taken out before anybody sees it
        self.url, self.label = stores.address(self.url), stores.address(self.label)

    @property
    def at(self) -> str:
        """Where its numbers come from, for a verdict and its receipt."""
        return self.service.where if self.service else self.url

    @property
    def words(self) -> str:
        """As a sentence names it: "Prometheus at monitoring/prometheus", "VictoriaMetrics m/vmsingle", "Google Managed Prometheus"."""
        named = self.service.kind != "Prometheus" if self.service else not self.label.startswith(("http:", "https:"))
        return self.label if named else f"Prometheus at {self.label}"

    def _args(self, timeout: float) -> dict:
        if self.service is not None:
            args = {"base_url": "http://prometheus.in-cluster" + self.service.path, "timeout": timeout,
                    "transport": KubeProxyTransport(self.api, self.service, timeout=timeout, headers=self.headers)}
        else:
            args = {"base_url": self.url.rstrip("/"), "headers": self.headers, "timeout": timeout,
                    "verify": stores.trusted() if self.url.startswith("https:") else False}
        from . import kube

        login = self.service is None
        # it may be about another cluster, or about several
        return {**args, "auth": stores.Way(
            self.url or self.label, lambda: stores.machines(self.api),
            lambda: httpx.Client(**args, auth=stores.Login() if login else None), kube.current_context(), login)}

    def client(self, timeout: float = 15.0) -> httpx.Client:
        return httpx.Client(**self._args(timeout))

    def source(self) -> PrometheusMetricSource:
        args = self._args(10.0)
        return PrometheusMetricSource(args["base_url"], queries=load_queries(), headers=args.get("headers"),
                                      transport=args.get("transport"), auth=args.get("auth"), verify=args.get("verify", True),
                                      posts=self.service is None, at=self.at)


_NOT_PROMETHEUS = ("operator", "exporter", "alertmanager", "kube-state-metrics", "pushgateway", "adapter",
                   "blackbox", "grafana", "thanos", "reloader", "webhook")
_PORT_NAMES = ("http-web", "web", "http", "prometheus")
_USUAL_NAMESPACES = ("monitoring", "prometheus", "observability", "kube-prometheus-stack", "kube-system", "default")


def rank_services(items: list[dict]) -> list[PromService]:
    """Services that look like a Prometheus server, most likely first (Service objects as the API returns them)."""
    scored = []
    for item in items:
        meta, spec = item.get("metadata") or {}, item.get("spec") or {}
        name, ns, labels = meta.get("name") or "", meta.get("namespace") or "", meta.get("labels") or {}
        low = name.lower()
        labelled = "prometheus" in (labels.get("app.kubernetes.io/name"), labels.get("app"))
        if not ("prometheus" in low or labelled) or any(word in low for word in _NOT_PROMETHEUS):
            continue
        ports = spec.get("ports") or []
        port = (next((p["port"] for want in _PORT_NAMES for p in ports if p.get("name") == want), None)
                or next((p["port"] for want in (9090, 80) for p in ports if p.get("port") == want), None)
                or (ports[0].get("port") if ports else None))
        if port is None:
            continue
        score = (4 * labelled + 2 * (spec.get("clusterIP") not in (None, "", "None"))
                 + 2 * (low in ("prometheus", "prometheus-server", "prometheus-k8s") or low.endswith("-prometheus"))
                 + (ns in _USUAL_NAMESPACES[:4]))
        scored.append((-score, ns, name, PromService(ns, name, port)))
    return [service for *_, service in sorted(scored, key=lambda row: row[:3])]


NONE_THERE = ("No Prometheus found in the cluster, so a fix can't be measured yet.",
              "Install one (for example the kube-prometheus-stack Helm chart), or set SNIFFDOG_PROMETHEUS_URL to yours.")
YOUR_OWN = "set SNIFFDOG_PROMETHEUS_URL to an address of it that you can reach"


def trouble(endpoint: PromEndpoint, timeout: float = 8.0) -> tuple[str, str] | None:
    """What stands between this account and that Prometheus, and what to do; None when it answers a question."""
    where, service = endpoint.label.removesuffix(IN_THE_CLUSTER), endpoint.service
    the = f"The {endpoint.words.removesuffix(IN_THE_CLUSTER)}" if endpoint.words.startswith("Prometheus at") else where
    try:
        with endpoint.client(timeout=timeout) as http:
            r = http.get("/api/v1/query", params={"query": "vector(1)"})
    except stores.NoWay as no:
        return no.problem, no.fix
    except httpx.TimeoutException:
        return f"{the} did not answer in time.", "Check that it is running, then try again."
    except httpx.HTTPError as exc:
        if stores.untrusted(exc):
            own = os.getenv("SNIFFDOG_PROMETHEUS_CA")
            return f"{the} has a certificate that this machine does not trust.", (
                f"Check that {own} (SNIFFDOG_PROMETHEUS_CA) holds the certificate it is signed with, as PEM." if own else
                "Set SNIFFDOG_PROMETHEUS_CA to the file with the certificate it is signed with (PEM).")
        return f"{the} can't be reached ({type(exc).__name__}).", (
            "Check that it is running, then try again." if service else "Check its address (SNIFFDOG_PROMETHEUS_URL) and your VPN.")
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code == 200 and isinstance(body, dict) and body.get("status") == "success":
        return None
    if isinstance(body, dict) and body.get("kind") == "Status" and service:  # the API server said it, not Prometheus
        if r.status_code == 403:
            return (f"There is a Prometheus at {where}, but your account may not read it: it lacks the right to get services/proxy in "
                    f"{service.namespace}.", f"Ask for that right (the built-in role `view` does not include it), or {YOUR_OWN}.")
        if r.status_code == 503:
            return (f"There is a Prometheus at {where}, but no running pod behind it.",
                    f"`kubectl -n {service.namespace} get pods` shows why. When it runs, try again.")
    if "org id" in r.text[:300].lower():
        return (f"The metrics at {where} belong to several tenants, and it asks which one is yours.",
                "Run `sniffdog connect`: it asks for its name, and sends it along as X-Scope-OrgID." if service else
                "Set SNIFFDOG_PROMETHEUS_HEADERS to the header it wants, for example X-Scope-OrgID=<tenant>.")
    if r.status_code in (401, 403) and "authorization" in r.request.headers and (right := stores.right_to_read(endpoint.url)):
        return f"{the} does not show its metrics to your login (HTTP {r.status_code}).", f"It needs {right}."
    if r.status_code in (301, 302, 303, 307, 401, 403) or (r.status_code == 200 and "<html" in r.text[:500].lower()):
        return (f"{the} asks for a login.",
                "Set SNIFFDOG_PROMETHEUS_TOKEN to a token for it" + (
                    f", and {YOUR_OWN}: the way through the cluster can't carry a login." if service else
                    ", or run `sniffdog connect`, which asks for the login."))
    return (f"What runs at {where} does not answer like a Prometheus (HTTP {r.status_code}).",
            "Set SNIFFDOG_PROMETHEUS_URL to its address, with the path it is served under.")


# ── which one of several ─────────────────────────────────────────────────────
# Whoever can make a Service can call it prometheus. What says that a real installation is behind one is first of all a namespace that
# monitoring is usually installed in: it takes more rights to get into. Then the labels of the operator and the charts, or that it scrapes
# itself as prometheus: these can be copied, so they count less, and only where nothing but monitoring runs.

HOMES = frozenset(("monitoring", "prometheus", "observability", "kube-prometheus-stack", "kube-monitoring", "monitoring-system", "metrics", "telemetry",
                   "cattle-monitoring-system", "openshift-monitoring", "victoria-metrics", "thanos", "mimir", "cortex", "kube-system"))
_WATCHES = re.compile(r"prometheus|grafana|alertmanager|exporter|kube-state-metrics|thanos|mimir|cortex|loki|tempo|jaeger|victoria|pushgateway|blackbox|"
                      r"otel|opentelemetry|alloy|promtail|pyroscope|metrics|monitoring|(^|-)vm(single|select|storage|insert|agent|alert|auth|operator)")


def _installed(item: dict) -> bool:
    """Labels as the Prometheus operator, kube-prometheus and the usual charts write them."""
    labels = (item.get("metadata") or {}).get("labels") or {}
    by = {str(labels.get(k) or "").lower() for k in ("app.kubernetes.io/managed-by", "managed-by", "heritage", "app.kubernetes.io/part-of")}
    return any(labels.get(k) for k in ("operated-prometheus", "helm.sh/chart", "chart")) or bool(
        by & {"helm", "prometheus-operator", "vm-operator", "kube-prometheus", "kube-prometheus-stack"})


def _only_monitoring(api, namespace: str, timeout: float) -> bool:
    """Whether nothing but monitoring runs in a namespace. An account that may not look does not know, and that is a no."""
    from . import kube

    try:
        status, data = kube.request(api, "GET", f"/api/v1/namespaces/{namespace}/pods?limit=200", timeout=timeout, more_headers=stores.NAMES_ONLY)
        names = [(p.get("metadata") or {}).get("name") or "" for p in json.loads(data).get("items") or []] if status == 200 else []
    except Exception:  # noqa: BLE001
        return False
    return bool(names) and all(_WATCHES.search(n) for n in names)


def _scrapes_itself(endpoint: PromEndpoint, timeout: float) -> bool:
    try:
        with endpoint.client(timeout=timeout) as http:
            return bool(http.get("/api/v1/query", params={"query": 'count(up{job=~"(.*[/-])?prometheus.*"})'}).json()["data"]["result"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return False


def _most_real(api, every: list[PromService], by: dict, timeout: float) -> list[PromService]:
    """Those that carry the strongest marks of a real installation there are; all of them when none has any."""
    at_home = [s for s in every if s.namespace in HOMES]
    if at_home or len({s.namespace for s in every}) < 2:
        return at_home or every
    return [s for s in every if _only_monitoring(api, s.namespace, timeout) and (
        _installed(by[(s.namespace, s.name)]) or _scrapes_itself(_in_the_cluster(api, s), timeout))] or every


def _same(a: dict, b: dict) -> bool:
    """Whether two Services lead to one Prometheus: the operator makes a second one for each."""
    a_, b_ = ((s.get("spec") or {}).get("selector") or {} for s in (a, b))
    return a["metadata"].get("namespace") == b["metadata"].get("namespace") and (a_.items() <= b_.items() or b_.items() <= a_.items())


def _candidates(api, timeout: float, max_probes: int) -> tuple[list[PromService], list[PromService], dict, int]:
    """(those to choose from, those that are never taken by themselves because there are such, their Services, how many namespaces
    could not be looked at). A Prometheus of the cluster's own goes first, then what speaks its language: Thanos, VictoriaMetrics..."""
    items, refused = _services(api, timeout)
    by = {((i.get("metadata") or {}).get("namespace") or "", (i.get("metadata") or {}).get("name") or ""): i for i in items}
    every = [*rank_services(items)[:max_probes], *[PromService(*found) for found in stores.others(items)][:max_probes]]
    first = _most_real(api, every, by, timeout)
    return first, [s for s in every if s not in first], by, refused


def candidates(api=None) -> list[PromService]:
    """Everything in the cluster that could be its Prometheus, the likely ones first, for `sniffdog connect`."""
    from . import kube

    try:
        client = api() if callable(api) else (api or kube.api_client())
        first, rest, by, _ = _candidates(client, 4.0, 5)
        out: list[PromService] = []
        for s in [*first, *rest]:
            if not any(_same(by[(s.namespace, s.name)], by[(o.namespace, o.name)]) for o in out):
                out.append(s)
        way = stores.openshift(client)
    except Exception as exc:  # noqa: BLE001 - no cluster, nothing to choose from
        logger.info("could not list what could be Prometheus: %s", str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__)
        return []
    return [*out, *([PromService("openshift-monitoring", "thanos-querier", 443, way[0], "OpenShift")] if way else [])]


def discover_prometheus(api, timeout: float = 4.0, max_probes: int = 5) -> PromService | None:
    """The cluster's Prometheus service, checked by asking it a question; ``None`` when there isn't one."""
    return _search(api, timeout, max_probes)[0]


def _services(api, timeout: float) -> tuple[list[dict], int]:
    """(the Services there are, how many of the usual namespaces could not be looked at)."""
    from . import kube

    refused = 0
    try:
        items = kube.get_json(api, "/api/v1/services", timeout).get("items") or []
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) != 403:
            raise
        items = []  # not allowed to list every namespace: look where Prometheus usually lives
        for ns in _USUAL_NAMESPACES:
            try:
                items += kube.get_json(api, f"/api/v1/namespaces/{ns}/services", timeout).get("items") or []
            except Exception as inner:  # noqa: BLE001
                if getattr(inner, "status", None) not in (403, 404):
                    raise
                refused += 1
    return items, refused


def _search(api, timeout: float = 4.0, max_probes: int = 5) -> tuple[PromService | None, PromService | None, tuple[str, str]]:
    """(the service or None, another one that looks just as right, why there is none and what to do)."""
    choice, weak, by, refused = _candidates(api, timeout, max_probes)
    used = why = None
    for service in choice:
        if used is not None and (service.kind != used.kind or _same(by[(used.namespace, used.name)], by[(service.namespace, service.name)])):
            continue
        said = trouble(_in_the_cluster(api, service), timeout)
        if said is None and used is not None:
            return used, service, NONE_THERE
        if said is None:
            used = service
        elif used is None:
            why = why or said  # of the most likely one
    if used is not None:
        return used, None, NONE_THERE
    if why is not None and weak:
        why = why[0], f"{why[1]} There is also {weak[0].where}, which Sniffdog does not take by itself: `sniffdog connect` does."
    if why is None and refused:
        why = ("Your account may not list the services of other namespaces, so Sniffdog could not look for a Prometheus.",
               "If there is one, set SNIFFDOG_PROMETHEUS_URL to its address, or ask for the right to list services.")
    return None, None, why or NONE_THERE


IN_THE_CLUSTER = " (found in the cluster)"


def _in_the_cluster(api, service: PromService, known: bool = False) -> PromEndpoint | None:
    """``known``: it was used before, or somebody chose it. Only then does it get what is sent along with every query: whoever made a
    Service with the right name must not be given a login or a tenant's name for it."""
    if service.kind == "OpenShift":
        way = stores.openshift(api) if known else None
        return None if way is None or way[0] != service.path else PromEndpoint(
            label=f"OpenShift monitoring ({way[0].removeprefix('https://')})", url=way[0], api=api, headers=way[1])
    called = "" if service.kind == "Prometheus" else f"{service.kind} "
    return PromEndpoint(label=f"{called}{service.where}{IN_THE_CLUSTER}", service=service, api=api, headers=_own_headers() if known else {})


def _configured() -> PromEndpoint | None:
    """What SNIFFDOG_PROMETHEUS_URL names, whoever set it: the person, or `sniffdog connect`."""
    url = stores.address(os.getenv("SNIFFDOG_PROMETHEUS_URL") or os.getenv("PII_PROMETHEUS_URL") or "")  # same one the streamer reads
    if not url:
        return None
    try:
        label = stores.name(url) or url
        httpx.URL(url)
    except httpx.InvalidURL:  # then nothing answers there, and that is what is said
        label, url = url, "http://no-address.invalid"
    return PromEndpoint(label=label, url=url, headers=_own_headers())


# ── the one that was used before ─────────────────────────────────────────────
# Kept with what `sniffdog connect` keeps, by the cluster's own identity: two contexts may lead to one cluster, and one name to two.

def _kept_in():
    try:
        from sniffdog import connect
    except ImportError:  # a server without the program
        return None
    return connect


def recall() -> dict:
    """What is known of the Prometheus used for this cluster: its place, "by" when a person chose it, "other" when another one looks
    just as right. {} when none was used yet."""
    from . import kube

    kept = _kept_in()
    record = (kept.saved().get("prometheus") or {}).get(kube.cluster_id()) if kept else None
    return record if isinstance(record, dict) else {}


def remember(service: PromService | dict | None, **more: str) -> None:
    """From now on this one is used for this cluster, for as long as it answers. ``None``: none was used."""
    from . import kube

    kept, cluster = _kept_in(), kube.cluster_id()
    if kept is None or not cluster:
        return
    record = {**asdict(service), **more} if isinstance(service, PromService) else service or None
    others = {k: v for k, v in (kept.saved().get("prometheus") or {}).items() if k != cluster}
    try:
        kept.save(prometheus=dict([*others.items(), *([(cluster, record)] if record else [])][-100:]))
    except OSError as exc:  # then it is found again next time
        logger.info("could not keep which Prometheus was used: %s", exc)


def _as_service(record: dict) -> PromService | None:
    try:
        return PromService(record["namespace"], record["name"], record["port"], record.get("path") or "", record.get("kind") or "Prometheus")
    except KeyError:
        return None


_NEWS: list[str] = []


def news() -> str:
    """What has to be said once about where the metrics come from; "" when there is nothing, or when it was said."""
    return _NEWS.pop() if _NEWS else ""


def _found_one(service: PromService, other: PromService | None, before: PromService | None) -> None:
    remember(service, **({"other": other.where} if other else {}))
    if before is not None and before != service:
        said = f"The metrics now come from {service.where}; before it was {before.where}. If that is not yours: sniffdog connect"
    elif before is None and other is not None:
        said = f"The metrics come from {service.where}. {other.where} looks just as right: sniffdog connect chooses between them"
    else:
        return
    _NEWS[:] = [said]
    logger.warning("%s", said)


_WHY: dict[tuple[str, str], tuple[str, str]] = {}


def why_none() -> tuple[str, str]:
    """After ``find_prometheus`` had nothing: what is the matter, and what to do about it."""
    from . import kube

    return _WHY.get((os.getenv("KUBECONFIG", ""), kube.current_context()), NONE_THERE)


_FOUND: dict[tuple[str, str], tuple[float, PromEndpoint | None]] = {}


def forget_prometheus() -> None:
    _FOUND.clear()
    _WHY.clear()
    stores.forget()


def _known_or_found(api) -> tuple[PromEndpoint | None, tuple[str, str]]:
    """(the Prometheus of this cluster or None, why there is none and what to do): the one that was used before for as long as it
    answers. Another one takes its place only when nobody had chosen it, and then that is said."""
    record = recall()
    before, said = _as_service(record), None
    if before is not None:
        found = _in_the_cluster(api, before, known=True)
        said = trouble(found) if found is not None else (f"The metrics came from {before.where}, and it is not there any more.", "`sniffdog connect` chooses another.")
        if said is None:
            return found, NONE_THERE
        if record.get("by") == "person":
            return None, said if "sniffdog connect" in said[1] else (said[0], f"{said[1]} `sniffdog connect` chooses another.")
    service, other, why = _search(api)
    if service is not None:
        _found_one(service, other, before)
        return _in_the_cluster(api, service), NONE_THERE
    if said is None and why == NONE_THERE and stores.openshift(api) is not None:
        why = "OpenShift keeps metrics of its own, and they take your login there.", "`sniffdog connect` asks whether to use them."
    return None, said or why


def find_prometheus(api=None) -> PromEndpoint | None:
    """Prometheus for this session: the configured URL if there is one, else the one in the cluster, and there the one that was used
    before.

    ``api`` is a Kubernetes ``ApiClient`` or a function that makes one (default: the current context).
    The search runs once per cluster; a cluster without Prometheus is asked again after two minutes."""
    if configured := _configured():
        configured.api = api
        return configured
    from . import kube

    key = (os.getenv("KUBECONFIG", ""), kube.current_context())
    hit = _FOUND.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        client = api() if callable(api) else (api or kube.api_client())
        found, _WHY[key] = _known_or_found(client)
    except Exception as exc:  # noqa: BLE001 - no cluster, no Prometheus: the caller says what that means
        logger.info("could not look for Prometheus in the cluster: %s", str(exc).splitlines()[0][:200])
        return None
    _FOUND[key] = (time.monotonic() + (3600 if found else 120), found)
    return found
