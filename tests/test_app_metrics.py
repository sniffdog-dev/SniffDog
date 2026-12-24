"""Errors and latency under the names each app has them: which are found, which are left alone, and what is said when there are none.

Read from what real apps wrote (see app_metrics_world). That the queries come out right in a real Prometheus is tested in
tests/integration/test_app_metrics_live.py."""

import asyncio
import json
import re

import httpx
import pytest

from backend.harness import families as F
from backend.harness.prometheus import DEFAULT_QUERIES, PrometheusMetricSource, load_queries, pods_entity

from . import app_metrics_world as W

KNOWN = W.everything()
ENTITY = "k8s/shop/checkout"
FOUND = {  # family: (its errors from, its latency from)
    "dotnet-builtin": ("http_server_request_duration_seconds_count", "http_server_request_duration_seconds"),
    "dotnet-net": ("http_request_duration_seconds_count", "http_request_duration_seconds"),
    "go-client-golang": ("http_requests_total", "http_request_duration_seconds"),
    "go-echo": ("echo_requests_total", "echo_request_duration_seconds"),
    "go-fiber": ("http_requests_total", "http_request_duration_seconds"),
    "go-gin": ("gin_requests_total", "gin_request_duration_seconds"),
    "go-grpc": ("grpc_server_handled_total", "grpc_server_handling_seconds"),
    "node-express": ("http_request_duration_seconds_count", "http_request_duration_seconds"),
    "node-fastify": ("http_request_duration_seconds_count", "http_request_duration_seconds"),
    "node-otel": ("http_server_request_duration_count", "http_server_request_duration"),
    "node-prom-client": ("http_requests_total", None),
    "py-django": ("django_http_responses_total_by_status_total", "django_http_requests_latency_including_middlewares_seconds"),
    "py-fastapi": ("http_requests_total", "http_request_duration_highr_seconds"),
    "py-flask": ("flask_http_request_total", "flask_http_request_duration_seconds"),
    "py-otel": ("http_server_request_duration_seconds_count", "http_server_request_duration_seconds"),
    "py-otel-old": ("http_server_duration_milliseconds_count", "http_server_duration_milliseconds"),
    "py-starlette-exporter": ("starlette_requests_total", "starlette_request_duration_seconds"),
    "py-starlette-prometheus": ("starlette_responses_total", "starlette_requests_processing_time_seconds"),
    "spring": ("http_server_requests_seconds_count", "http_server_requests_seconds"),
    "spring-as-it-comes": ("http_server_requests_seconds_count", None),
    "istio": ("istio_requests_total", "istio_request_duration_milliseconds"),
    "istio-grpc": ("istio_requests_total", "istio_request_duration_milliseconds"),
    "linkerd": ("response_total", "response_latency_ms"),
    "vertx": ("vertx_http_server_requests_total", "vertx_http_server_response_time_seconds"),
    "ktor": ("ktor_http_server_requests_seconds_count", "ktor_http_server_requests_seconds"),
    "rack": ("http_server_requests_total", "http_server_request_duration_seconds"),
    "rails-yabeda": ("rails_requests_total", "rails_request_duration_seconds"),
    "axum": ("axum_http_requests_total", "axum_http_requests_duration_seconds"),
    "phoenix": ("shop_web_prom_ex_phoenix_http_requests_total", "shop_web_prom_ex_phoenix_http_request_duration_milliseconds"),
    "traefik": ("traefik_entrypoint_requests_total", "traefik_entrypoint_request_duration_seconds"),
    "ingress-nginx": ("nginx_ingress_controller_requests", "nginx_ingress_controller_request_duration_seconds"),
    "grpc-java": ("grpc_server_handled_total", "grpc_server_handled_latency_seconds"),
    "grpc-otel": ("rpc_server_call_duration_seconds_count", "rpc_server_call_duration_seconds"),
    "grpc-otel-old": ("rpc_server_duration_milliseconds_count", "rpc_server_duration_milliseconds"),
    "own-prefix": ("checkout_http_requests_total", "checkout_http_request_duration_seconds"),
    "beyla": ("http_server_request_duration_seconds_count", "http_server_request_duration_seconds"),
    "hubble": ("hubble_http_requests_total", "hubble_http_request_duration_seconds"),
}


def choose(series: list, rates: dict | None = None, workload: str = "checkout", own: tuple = (), at: int = 0) -> F.Found:
    """``rates``: {what is counted: requests a second}, as the second question would tell."""
    rows = W.rows(series, at)
    ways = F.candidates(rows, workload, own)
    second = [{"metric": {"as": str(i)}, "value": [0, str(rates[c.count])]} for i, c in enumerate(ways) if rates and c.count in rates]
    return F.choose(rows, second, ways, workload)


def names_of(found: F.Found) -> tuple:
    return tuple((found.readings.get(m) or {}).get("from") for m in ("error_rate", "p99_latency"))


def counted(series: list, selector: str) -> float:
    """What the series that a selector picks add up to."""
    name, inside = re.fullmatch(r"(\w+)\{(.*)\}", selector).groups()
    parts = [p for p in re.findall(r'(\w+)(=~|!~|!=|=)"((?:[^"\\]|\\.)*)"', inside) if "$" not in p[2]]
    holds = {"=": lambda a, b: a == b, "!=": lambda a, b: a != b, "=~": lambda a, b: bool(re.fullmatch(b, a)), "!~": lambda a, b: not re.fullmatch(b, a)}
    return sum(v for n, labels, v in series if n == name and all(holds[op](labels.get(label, ""), want) for label, op, want in parts))


def test_the_table_covers_every_family_there_is_data_for():
    assert set(FOUND) == set(KNOWN)


@pytest.mark.parametrize("family", sorted(FOUND))
def test_what_real_apps_write_is_recognised_and_its_errors_come_out_right(family):
    found = choose(KNOWN[family]["bad"], at=[p for p, _ in F.WHERE].index(W.FROM_OUTSIDE[family][0]) if family in W.FROM_OUTSIDE else 0)
    assert names_of(found) == FOUND[family]
    failed, whole = found.readings["error_rate"]["query"].removeprefix("100 * (sum(").split(") or 0 * ")
    for kind, share in (("bad", 80 / 400), ("good", 8 / 400)):
        series = KNOWN[family][kind]
        bad = sum(counted(series, s) for s in re.findall(r"rate\((\w+\{.*?\})\[2m\]\)", failed))
        every = counted(series, re.search(r"rate\((\w+\{.*?\})\[2m\]\)", whole)[1])
        assert bad / every == pytest.approx(share, rel=0.03)  # a page for probes and one for metrics are asked too
    if family in W.FROM_OUTSIDE:
        pod, namespace = W.FROM_OUTSIDE[family]
        assert f'{namespace}="$namespace",{pod}=~"$deployment-' in found.readings["p99_latency"]["query"]


@pytest.mark.parametrize("family,why,step", [
    ("node-prom-client", "ready-made percentiles, which can't be put together", "Let the app record http_request_duration_seconds as a histogram"),
    ("spring-as-it-comes", "keeps latency only as a mean", "management.metrics.distribution.percentiles-histogram.http.server.requests=true")])
def test_a_mean_is_never_shown_as_the_99th_percentile(family, why, step):
    found = choose(KNOWN[family]["bad"])
    assert "p99_latency" not in found.readings and why in found.lacks["p99_latency"][0] and step in found.lacks["p99_latency"][1]


# ── two at once ──────────────────────────────────────────────────────────────

APP = W.library("http_requests_total", "http_request_duration_seconds", "code")(*W.requests("bad"))
BOTH = W.parse("\n".join([*APP, *W.istio(*W.requests("bad"))]))


@pytest.mark.parametrize("mesh,app,goes_by", [
    (20.0, 20.0, "istio_requests_total"),  # the same requests, counted twice: one of them
    (20.0, 20.6, "istio_requests_total"),  # the app counts the probes too
    (0.2, 20.0, "http_requests_total"),  # most of its ports are kept out of the mesh
    (0.0, 0.3, "http_requests_total"),  # nothing comes through the mesh
    (0.0, 0.0, "istio_requests_total"),  # nobody asks it anything now
])
def test_a_mesh_and_the_app_are_never_added_up(mesh, app, goes_by):
    found = choose(BOTH, {"istio_requests_total": mesh, "http_requests_total": app})
    assert found.readings["error_rate"]["from"] == found.readings["traffic"]["from"] == goes_by
    assert ("istio" in found.readings["p99_latency"]["from"]) == ("istio" in goes_by)


def test_each_number_says_which_metric_it_is_from():
    """The mesh's own, and from the app what the mesh does not have."""
    few = [(n, labels, v) for n, labels, v in W.parse("\n".join(W.istio(*W.requests("bad")))) if "duration" not in n]
    found = choose([*few, *W.parse("\n".join(APP))], {"istio_requests_total": 20.0, "http_requests_total": 20.0})
    assert names_of(found) == ("istio_requests_total", "http_request_duration_seconds")
    assert found.readings["traffic"]["from"] == "istio_requests_total" and "http_requests" not in found.readings["error_rate"]["query"]


def test_calls_to_somebody_else_are_not_its_own_requests():
    away = W.parse("\n".join(line for line in W.istio(*W.requests("bad")) if 'reporter="source"' in line))
    clients = W.parse("\n".join(W.counter("http_client_requests_total", {"code": "500"}, 9) + W.counter("payments_http_requests_total", {"code": "500"}, 9)))
    assert choose(away).readings == {} == choose(clients).readings
    why, step = choose(clients).lacks["error_rate"]
    assert "payments_http_requests_total looks close" in why and "http_client" not in why  # it may be the calls to the payments app
    assert '{"requests": "payments_http_requests_total"}' in step


def test_of_two_containers_that_count_the_same_request_one_is_taken():
    twice = [(n, {**labels, "container": c}, v) for c in ("app", "nginx") for n, labels, v in W.parse("\n".join(APP))]
    rows = W.rows(twice)
    way = F.candidates(rows, "checkout")[1]
    second = [{"metric": {"as": "1", "container": c}, "value": [0, v]} for c, v in (("app", "12"), ("nginx", "20"))]
    assert way.several and 'container="nginx"' in F.choose(rows, second, F.candidates(rows, "checkout"), "checkout").readings["error_rate"]["query"]


# ── right numbers, or none ───────────────────────────────────────────────────

def source(answer, **kw) -> PrometheusMetricSource:
    def respond(request):
        said = answer(request.url.path, request.url.params.get("query", ""))
        return httpx.Response(400 if said is None else 200, json={"status": "error" if said is None else "success", "data": said if isinstance(said, list) and said and isinstance(said[0], str) else {"result": said or []}})
    return PrometheusMetricSource("http://prom", transport=httpx.MockTransport(respond), **kw)


def one(value: float) -> list[dict]:
    import time

    return [{"metric": {}, "value": [time.time(), str(value)]}]


def test_no_errors_is_not_said_where_nobody_writes_them_down():
    """Found in 0.4.1: with status="failed" instead of a code, the usual query answered 0."""
    words = W.parse("\n".join(W.counter("http_requests_total", {"status": "ok"}, 400) + W.counter("http_requests_total", {"status": "failed"}, 80)))
    s = source(lambda path, q: W.rows(words) if "count by (__name__" in q else one(0.0))
    assert asyncio.run(s.read(ENTITY, "error_rate")) is None and asyncio.run(s.read(ENTITY, "requests_per_second")) == 0.0
    why, step = asyncio.run(s.lacks(ENTITY, "error_rate"))
    assert "says in words how they ended (status is failed or ok)" in why and "Let the label `status` hold the HTTP status code" in step


@pytest.mark.parametrize("series,step", [
    ([("nginx_http_requests_total", {}, 9.0)], "Read them from the app behind it, or from a service mesh"),
    ([("http_server_requests_seconds_count", {"uri": "/"}, 9.0)], "Let Spring Boot keep the tag `status`"),
    ([("http_requests_total", {}, 9.0)], "as a label, such as `code` or `status`")])
def test_the_advice_about_how_requests_ended_can_be_followed(series, step):
    """Found in a review: "add the label `code`" is no advice for nginx, whose page does not know it, nor for Spring, which calls it status."""
    why, advice = choose(series).lacks["error_rate"]
    assert "but not how they ended" in why and step in advice


def test_it_is_asked_once_and_both_sides_of_a_test_are_read_the_same_way():
    asked = []

    def answer(path, q):
        asked.append(q)
        return W.rows(KNOWN["istio"]["bad"]) if "count by (__name__" in q else one(1.0)
    s = source(answer)

    async def test():
        chosen = await s.reading(ENTITY, ["error_rate", "p99_latency", "restart_count"])
        assert set(chosen) == {"error_rate", "p99_latency", "traffic"}
        s.read_alike([ENTITY, "k8s/shop/checkout-sdt1", "k8s/shop/checkout-sdb1"], chosen)
        for name in ("checkout", "checkout-sdt1", "checkout-sdb1"):
            await s.read(f"k8s/shop/{name}", "error_rate")
        await s.read_pods(pods_entity("shop", ["checkout-7d9c6b7f5-x7k2p", "checkout-7d9c6b7f5-lj4xq"]), "error_rate")
    asyncio.run(test())
    assert sum("count by (__name__" in q for q in asked) == 1 and sum("timestamp(up)" in q for q in asked) == 1
    asked = [q for q in asked if "timestamp(up)" not in q]
    assert all("istio_requests_total" in q for q in asked[2:]) and 'pod=~"checkout-7d9c6b7f5-x7k2p|checkout-7d9c6b7f5-lj4xq"' in asked[-1]


def test_without_a_common_way_there_is_no_number_for_either_side():
    """Found in a review: when the way of reading could not be found out in time, each side of the test looked for its own."""
    asked, names = [], ("k8s/shop/checkout", "k8s/shop/checkout-sdt1a2b3c", "k8s/shop/checkout-sdb1a2b3c")
    few = pods_entity("shop", ["checkout-5d4f8b7c9-x2x4z", "checkout-5d4f8b7c9-z7k2p"])

    def answer(path, q):  # each side has metrics of another family
        asked.append(q)
        if "count by (__name__" not in q:
            return [{"metric": {"pod": "checkout-5d4f8b7c9-x2x4z"}, "value": one(5.0)[0]["value"]}] if "by (pod)" in q else one(5.0)
        return W.rows(KNOWN["spring" if "-sdt" in q else "go-echo"]["bad"])
    s = source(answer)

    async def test():
        s.read_alike(list(names), {})
        for entity in (*names, few):
            assert [await s.read(entity, m) for m in ("error_rate", "p99_latency", "requests_per_second")] == [None] * 3
            assert await s.read_pods(entity, "error_rate") == {} and s.query_for(entity, "error_rate") is None
            assert await s.read(entity, "memory_usage") == 5.0  # this one has the same name everywhere
            assert await s.read_traffic(entity) == {"checkout-5d4f8b7c9-x2x4z": 5.0}
        assert not any("count by (__name__" in q or "http_" in q for q in asked) and any("network_receive_bytes" in q for q in asked)
        s.read_alike(list(names), None)  # the test is over
        assert await s.read(names[0], "error_rate") == 5.0 and any("echo_requests_total" in q for q in asked)
    asyncio.run(test())


@pytest.mark.parametrize("age,read", [(20.0, 5.0), (240.0, None), (None, 5.0)])  # None: a store that can't say
def test_during_a_test_what_a_prometheus_that_stands_still_knew_is_not_now(age, read, monkeypatch):
    """Found in a review: an instant query answers with samples up to five minutes old, and calls them now."""
    from backend.harness import prometheus as P

    def answer(path, q):
        if "timestamp(up)" in q:
            return [] if age is None else [{"metric": {}, "value": [0, str(age)]}]
        return [{"metric": {"pod": "a"}, "value": one(5.0)[0]["value"]}] if "by (pod)" in q else one(5.0)
    s = source(answer)

    async def test():
        assert await s.read(ENTITY, "memory_usage") == 5.0  # nothing is being tested
        s.read_alike([ENTITY], {})
        assert await s.read(ENTITY, "memory_usage") == read and await s.read_traffic(ENTITY) == ({"a": 5.0} if read else {})
        assert await s.read_pods(ENTITY, "memory_usage") == ({"a": 5.0} if read else {})
        s.read_alike([ENTITY], None)
        assert await s.read(ENTITY, "memory_usage") == 5.0
    asyncio.run(test())


def test_the_usual_names_are_a_common_way_too_when_the_question_about_names_fails():
    """A Prometheus that refuses the long question, and has the usual metrics: the workload can be read, so its test can be, too."""
    def answer(path, q):
        return None if "count by (__name__" in q or path.endswith("/values") else one(7.0) if "http_requests_total" in q else []
    s = source(answer)

    async def test():
        chosen = await s.reading(ENTITY, ["error_rate", "p99_latency"])
        assert {m: r["from"] for m, r in chosen.items()} == {"error_rate": "http_requests_total", "traffic": "http_requests_total"}
        side = "k8s/shop/checkout-sdt1a2b3c"
        s.read_alike([ENTITY, side], chosen)
        assert await s.read(side, "error_rate") == 7.0 and await s.read(side, "p99_latency") is None
        assert await s.reading(ENTITY, ["error_rate"]) == {m: chosen[m] for m in chosen}  # asked again during the test: the same
    asyncio.run(test())


def test_both_sides_are_told_apart_by_the_same_kind_of_traffic():
    """Requests on one side and bytes on the other are no comparison: a copy that got no request yet has none."""
    def answer(path, q):
        if "count by (__name__" in q:
            return W.rows(KNOWN["istio"]["bad"])
        return [] if "istio" in q and "-sdt" in q else [{"metric": {"pod": "x"}, "value": one(9.0)[0]["value"]}]
    s = source(answer)

    async def test():
        sides = [ENTITY, "k8s/shop/checkout-sdt1a2b3c", "k8s/shop/checkout-sdb1a2b3c"]
        s.read_alike(sides, await s.reading(ENTITY, ["memory_usage"]))
        assert [await s.read_traffic(e) for e in sides] == [{"x": 9.0}, {}, {"x": 9.0}]
    asyncio.run(test())


def test_a_service_that_takes_no_pattern_for_a_name_is_asked_by_name():
    """Google's and Azure's."""
    asked = []

    def answer(path, q):
        asked.append(path + " " + q)
        if path.endswith("/values"):
            return ["go_goroutines", "http_requests_total", "istio_request_duration_milliseconds_bucket", "istio_requests_total", "up"]
        if "__name__=~" in q:
            return None
        if "count by (__name__" in q:
            assert "go_goroutines" not in q and 'istio_request_duration_milliseconds_bucket{le="+Inf",' in q
            return [{**r, "metric": {**{k: v for k, v in r["metric"].items() if k != "__name__"}, "as": r["metric"]["__name__"]}} for r in W.rows(KNOWN["istio"]["bad"])]
        return one(1.0)
    found = asyncio.run(source(answer).found(ENTITY))
    assert names_of(found) == FOUND["istio"] and sum("/values" in a for a in asked) == 1


REFUSED = {"status": "error", "errorType": "execution", "error": "query processing would load too many samples into memory"}


@pytest.mark.parametrize("fails,why,step", [
    (lambda: httpx.ReadTimeout("slow"), "Prometheus did not answer in time", "Try again"),
    (lambda: httpx.ConnectError("no"), "Prometheus can't be reached (ConnectError)", "VPN"),
    (lambda: httpx.Response(503, text="busy"), "Prometheus answered with an error (HTTP 503)", "sniffdog doctor"),
    (lambda: httpx.Response(422, json=REFUSED), "(HTTP 422: query processing would load too many samples into memory)", "its own log"),
    (lambda: httpx.Response(200, json=REFUSED), "Prometheus refuses the question: query processing would load", "its own log"),
    (lambda: httpx.Response(200, json={"status": "success", "data": {"result": [{"metric": {}, "value": [0, "NaN"]}]}}), None, None)])
@pytest.mark.parametrize("known", [True, False])  # whether it was found out before how its requests are counted
def test_a_question_without_an_answer_is_not_a_workload_nobody_uses(fails, why, step, known):
    """Found in a review: "nobody has sent it a request" was said for every empty answer, also when Prometheus had timed out."""
    broken = [False]

    def respond(request):
        q = request.url.params.get("query", "")
        if broken[0]:
            said = fails()
            if isinstance(said, Exception):
                raise said
            return said
        return httpx.Response(200, json={"status": "success", "data": {"result": W.rows(KNOWN["istio"]["bad"]) if "count by (__name__" in q else one(1.0)}})
    s = PrometheusMetricSource("http://prom", transport=httpx.MockTransport(respond))

    async def test():
        if known:
            await s.found(ENTITY)
        broken[0] = True
        assert await s.read(ENTITY, "error_rate") is None
        said = [await s.lacks(ENTITY, m) for m in ("error_rate", "memory_usage")]
        broken[0] = False
        return said, await s.lacks(ENTITY, "error_rate")
    said, later = asyncio.run(test())
    assert later is None  # by then there is a number
    if why is None:  # it answered, and what it says is that there is nothing: not a word about requests that nobody counted
        assert said[1] is None and "request" not in str(said[0] or "").split(", but")[-1]
    else:
        assert all(why in said_[0] and step in said_[1] for said_ in said), said


@pytest.mark.parametrize("requests,said", [("0", "nobody has sent it a request in the last minutes"), (None, "Prometheus has had nothing about it for the last minutes"),
                                           ("3", None)])
def test_nobody_uses_it_is_said_only_when_it_is_so(requests, said):
    def answer(path, q):
        if "count by (__name__" in q:
            return W.rows(KNOWN["istio"]["bad"])
        asked_for_requests = "/" not in q and "histogram" not in q
        return [{"metric": {}, "value": [one(1)[0]["value"][0], requests]}] if asked_for_requests and requests else []
    why = asyncio.run(source(answer).lacks(ENTITY, "p99_latency"))
    assert why is None if said is None else "istio_request_duration_milliseconds" in why[0] and said in why[0]


@pytest.mark.parametrize("takes_post,posts", [(True, True), (405, True), (403, True), (None, False)])  # None: through the API server
def test_a_long_question_is_posted_or_asked_in_parts(takes_post, posts):
    """Found in a review: 22 KB in one address, which few servers take."""
    names = [f"{f.count or f.time + '_count'}" for f in F.FAMILIES if "*" not in f.count + f.time]
    asked = []

    def respond(request):
        q = dict(httpx.QueryParams(request.content.decode())).get("query", "") if request.method == "POST" else request.url.params.get("query", "")
        asked.append((request.method, len(request.url.raw_path), q))
        if request.url.path.endswith("/values"):
            return httpx.Response(200, json={"status": "success", "data": names + ["istio_request_duration_milliseconds_bucket"]})
        if request.method == "POST" and takes_post is not True:
            return httpx.Response(takes_post)
        if "__name__=~" in q:
            return httpx.Response(400, json={"status": "error", "error": "no pattern"})
        rows = one(1.0)
        if "count by (__name__" in q:  # what a store says to these parts: only of the names in them
            rows = [{**r, "metric": {**{k: v for k, v in r["metric"].items() if k != "__name__"}, "as": r["metric"]["__name__"]}}
                    for r in W.rows(KNOWN["istio"]["bad"]) if f'({r["metric"]["__name__"]}{{' in q]
        return httpx.Response(200, json={"status": "success", "data": {"result": rows}})
    s = PrometheusMetricSource("http://prom", transport=httpx.MockTransport(respond), posts=posts)
    assert names_of(asyncio.run(s.found(ENTITY))) == FOUND["istio"]
    assert max(n for _, n, _ in asked) < 6200
    exact = [(method, q) for method, _, q in asked if "istio_requests_total{" in q or "up{" in q or '"as", "' in q]
    assert ("POST" in {m for m, _ in exact}) == (takes_post is not None) and len(exact) >= (1 if takes_post is True else 4)
    assert sum(m == "POST" for m, _ in exact) <= 1  # refused once, it is not tried again


def test_a_store_that_does_not_answer_changes_nothing():
    s = source(lambda path, q: None)
    assert asyncio.run(s.found(ENTITY)) is None and asyncio.run(s._template(ENTITY, "error_rate")) == DEFAULT_QUERIES["error_rate"]


# ── what somebody wrote or named ─────────────────────────────────────────────

def test_a_query_somebody_wrote_wins_and_a_name_is_enough(monkeypatch, tmp_path):
    monkeypatch.setenv("SNIFFDOG_PROM_QUERIES", json.dumps({"error_rate": "vector(42)", "latency": "shop_took_ms"}))
    assert load_queries()["error_rate"] == "vector(42)" and load_queries()["p99_latency"] == DEFAULT_QUERIES["p99_latency"]
    own = F.named(F.written())
    assert [(f.time, f.ms) for f in own] == [("shop_took_ms", True)]
    asked = []
    s = source(lambda path, q: asked.append(q) or one(42.0), queries=load_queries())
    assert asyncio.run(s.read(ENTITY, "error_rate")) == 42.0 and asked == ["vector(42)"]
    mine = tmp_path / "queries.json"
    mine.write_text('{"requests": ["cart_calls_total", "checkout_calls_total"]}', encoding="utf-8")
    monkeypatch.setenv("SNIFFDOG_PROM_QUERIES", str(mine))
    calls = W.parse("\n".join(W.counter("checkout_calls_total", {"code": "200"}, 1)))
    assert choose(calls, own=F.named(F.written())).readings["error_rate"]["from"] == "checkout_calls_total"


@pytest.mark.parametrize("series,why,step", [
    ([], "the app's own metrics are not in Prometheus", "PodMonitor"),
    ([("up", {}, 1.0)], "scraped, but have no metric about errors that Sniffdog knows (Istio, Linkerd, OpenTelemetry, Spring Boot, gRPC and", "service mesh"),
    ([("up", {}, 1.0), ("target_info", {}, 1.0)], "without the name of the pod", "promote_resource_attributes"),
    ([("up", {}, 1.0), ("shop_calls_total", {"code": "200"}, 1.0)], "shop_calls_total looks close", '{"requests": "shop_calls_total"}')])
def test_when_nothing_fits_the_reason_and_one_next_step_are_said(series, why, step):
    said = choose(series).lacks["error_rate"]
    assert why in said[0] and step in said[1]


# ── only its own pods, only what can be compared ─────────────────────────────

OWN = ("api-5d4f8b7c9-x2x4z", "api-7b544877d5-z7k2p")
NEIGHBOURS = ("api-redis-0", "api-agent-x7k2p", "api-migrate-abcde", "api-migrate-28xk4", "my-api-5d4f8b7c9-x2x4z")  # a StatefulSet's, a DaemonSet's, a Job's


def picks(query: str) -> list[str]:
    """The patterns for names of pods in a query."""
    return re.findall(r'\b(?:pod|k8s_pod_name|kubernetes_pod_name|pod_name|destination_pod|exported_pod)=~?"((?:[^"\\]|\\.)*)"', query)


def test_no_reading_of_a_workload_counts_a_neighbour_whose_name_begins_alike():
    """Found in a review: the pattern of the Deployment `api` also took the pods of api-redis, api-agent and the Job api-migrate."""
    asked = []

    def answer(path, q):
        asked.append(q)
        return W.rows(KNOWN["istio"]["bad"]) if "count by (__name__" in q else one(1.0)

    async def everything_read():
        for s in (source(answer), source(lambda path, q: asked.append(q) or one(1.0))):  # with metrics of its own, and without
            for metric in DEFAULT_QUERIES:
                await s.read("k8s/shop/api", metric)
                for by_pod in (s.read_pods, s.read_levels, s.known_spread, s.known_drift):
                    await by_pod("k8s/shop/api", metric)
                await s.read_pods_ago("k8s/shop/api", metric, 3600)
            await s.read_traffic("k8s/shop/api")
    asyncio.run(everything_read())
    seen = {p for q in asked for p in picks(q) if "$" not in p}
    assert len(asked) > 60 and seen
    for pattern in seen:
        assert all(re.fullmatch(pattern, pod) for pod in OWN), pattern
        assert not any(re.fullmatch(pattern, pod) for pod in NEIGHBOURS), pattern


def test_a_dot_in_a_name_is_a_dot():
    """Found in a review: `my.app` also took the pods of `myxapp`."""
    mine = {"jobs": 'sum(done{namespace="$namespace",pod=~"$deployment-.*",app="$deployment",queue!~"$deployment|x"})'}
    s = source(lambda path, q: one(1.0), queries={**DEFAULT_QUERIES, **mine})
    assert s.query_for("k8s/shop/my.app", "jobs") == 'sum(done{namespace="shop",pod=~"my[.]app-.*",app="my.app",queue!~"my[.]app|x"})'
    for metric in ("memory_usage", "restart_count", "available_replicas"):
        query = s.query_for("k8s/shop/my.app", metric)
        assert not any(re.fullmatch(p, "myxapp-5d4f8b7c9-x2x4z") for p in picks(query)) and ("my[.]app" in query or 'deployment="my.app"' in query)


def test_the_brief_does_not_count_a_neighbour_either():
    from backend.harness import casualties, kinds
    from sniffdog import brief_cli

    assert {casualties.workload_of_pod_name(p) for p in OWN} == {"api"}
    assert [casualties.workload_of_pod_name(p) for p in NEIGHBOURS] == ["api-redis-0", "api-agent", "api-migrate-abcde", "api-migrate", "my-api"]
    for pod in (*OWN, *NEIGHBOURS):
        of, pattern = kinds.by_pod_name(pod)
        assert re.fullmatch(pattern, pod) and not any(re.fullmatch(pattern, other) for other in (*OWN, *NEIGHBOURS)
                                                      if kinds.by_pod_name(other)[0] != of)
    rows = [{"metric": {"namespace": "shop", "pod": pod, "container": "app"}, "value": [0, v]}
            for pod, v in (*((p, "100") for p in OWN), *((p, "9000") for p in NEIGHBOURS))]
    assert brief_cli._by_workload(rows, 1, {("shop", "api")}, None) == {("shop", "api", "app"): [100.0, 2]}


# ── in a test ────────────────────────────────────────────────────────────────

class Named:
    """A metrics source that says where its numbers are from, around the scripted one."""

    def __init__(self, inner, readings):
        self.inner, self.readings, self.alike = inner, readings, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def reading(self, entity, metrics):
        return self.readings

    def read_alike(self, entities, readings, began_at=""):
        self.alike.append((tuple(entities), readings))


def test_the_verdict_and_the_receipt_say_where_the_numbers_are_from():
    from backend.harness import receipts

    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    chosen = {"memory_usage": {"from": "shop_memory", "query": 'shop_memory{pod=~"$deployment"}'}}
    ref.harness.metrics = Named(ref.harness.metrics, chosen)
    run(ref.approve(s["submission_id"], by="alice"))
    view, receipt = ref.view(s["submission_id"]), ref.workspace.issue_receipt(s["contract_id"])
    assert view["words"] == "proven" and view["read_from"] == "shop_memory"
    measured = receipt["proof"]["measured"]["metrics"][0]
    assert (measured["from"], measured["query"]) == ("shop_memory", chosen["memory_usage"]["query"])
    assert "from `shop_memory`, on both sides" in receipts.render_markdown(receipt)
    sides = {e for entities, _ in ref.harness.metrics.alike for e in entities}
    assert len(sides) == 3  # the workload, the changed copies and the unchanged ones
    assert ref.harness.metrics.alike[-1][1] is None and set(ref.harness.metrics.alike[-1][0]) == sides  # and in the end they are free again


def test_two_sides_beyond_the_end_of_a_histogram_are_not_the_same():
    """Both read "1000 ms" because the last bucket ends there. That is no comparison, and no verdict against the fix."""
    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    inner = ref.harness.metrics

    class Slow(Named):
        async def read(self, entity, metric):
            return 1000.0

        async def read_pods(self, entity, metric):
            return {"a": 1000.0, "b": 1000.0}
    ref.harness.metrics = Slow(inner, {"memory_usage": {"from": "x", "query": "x", "ends": 1000.0}})
    run(ref.approve(s["submission_id"], by="alice"))
    view = ref.view(s["submission_id"])
    assert view["words"] == "couldn't tell" and "its last bucket ends at 1s" in view["sentence"]
