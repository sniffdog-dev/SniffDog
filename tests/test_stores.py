"""Metrics where companies keep them: the login each place asks for, one cluster's part of a store with several, and how
`sniffdog connect` gets there. The clouds themselves are pretended; Amazon's signature is compared with its own library's."""

import base64
import http.server
import json
import os
import re
import ssl
import threading
import urllib.parse
from types import SimpleNamespace as NS

import httpx
import pytest

from backend.harness import kube, stores
from backend.harness import prometheus as P

GOOGLE = "https://monitoring.googleapis.com/v1/projects/shop-prod/location/global/prometheus"
AMAZON = "https://aps-workspaces.eu-west-1.amazonaws.com/workspaces/ws-1"
AZURE = "https://shop-abcd.eastus.prometheus.monitor.azure.com"
VARIABLES = ("URL", "TOKEN", "HEADERS", "USER", "PASSWORD", "CA", "ONLY")


@pytest.fixture(autouse=True)
def nothing_set(monkeypatch, tmp_path):
    from sniffdog import backends, connect

    for name in VARIABLES:  # set first, so that what `connect` puts there itself is gone after the test
        monkeypatch.setenv(f"SNIFFDOG_PROMETHEUS_{name}", "")
        monkeypatch.delenv(f"SNIFFDOG_PROMETHEUS_{name}")
    monkeypatch.setattr(backends, "HOME", tmp_path)
    monkeypatch.setattr(connect, "_OURS", {})
    monkeypatch.setattr(kube, "current_context", lambda *a: "gke_shop-prod_europe-west1_main")
    P.forget_prometheus()
    yield
    P.forget_prometheus()


# ── one cluster's part of it ─────────────────────────────────────────────────

@pytest.mark.parametrize("asked,limited", [
    ("up", 'up{C}'),
    ("sum(rate(http_requests_total{code=~\"5..\"}[2m])) by (pod)", 'sum(rate(http_requests_total{C,code=~"5.."}[2m])) by (pod)'),
    ("sum by (pod, le) (x_bucket) / on (pod) group_left (node) kube_pod_info", "sum by (pod, le) (x_bucket{C}) / on (pod) group_left (node) kube_pod_info{C}"),
    ('label_replace(up{job="a{b}"}, "x", "$1", "pod", "(.*)") or vector(0)', 'label_replace(up{C,job="a{b}"}, "x", "$1", "pod", "(.*)") or vector(0)'),
    ('{__name__=~"a|b"}', '{C,__name__=~"a|b"}'),
    ('x{cluster!=""}', 'x{C,cluster!=""}'), ('x{ cluster =~ ".*" }', 'x{C, cluster =~ ".*" }'), ("x{cluster!~'dev.*'}", "x{C,cluster!~'dev.*'}"),
    ('x{cluster=""}', 'x{C,cluster=""}'), ('x{job="cluster=\\"y\\""}', 'x{C,job="cluster=\\"y\\""}'), ('{"cluster"="other"}', '{"cluster"="other"}'),
    ("max_over_time(x[1h:5m] offset 1d) > bool 1e3", "max_over_time(x{C}[1h:5m] offset 1d) > bool 1e3"),
    ('x{cluster="other"} unless y{}', 'x{cluster="other"} unless y{C}'),
    ("time() - 60 * count without (pod) (x)", "time() - 60 * count without (pod) (x{C})"),
])
def test_every_selector_is_limited_to_this_cluster(asked, limited):
    one = 'cluster="prod"'
    assert stores.only(asked, one) == limited.replace("C}", one + "}").replace("{C,", "{" + one + ",")
    assert stores.only(asked, "") == asked


def test_the_machines_are_read_from_the_cluster_itself(monkeypatch):
    from .pretend import Pretend as Cluster

    monkeypatch.undo()  # the real way there, through the kubeconfig
    with Cluster() as cluster:
        for name in ("ip-10-0-1-1.ec2.internal", "ip-10-0-1-2.ec2.internal"):
            cluster.node(name)
        monkeypatch.setenv("KUBECONFIG", cluster.kubeconfig)
        monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
        assert set(stores.machines(None)) == set(stores.machines(kube.api_client)) >= {"ip-10-0-1-1.ec2.internal", "ip-10-0-1-2.ec2.internal"}
        cluster.may = lambda verb, group, resource, namespace: resource != "nodes"
        assert stores.machines(None) == []


def knows(*series, up=()):
    """A store with these series, [(name, labels)], that answers the questions about machines as Prometheus does."""
    held = [*series, *(("up", labels) for labels in up)]
    signs = {"=": lambda a, b: a == b, "!=": lambda a, b: a != b, "=~": lambda a, b: re.fullmatch(b, a) is not None}

    def pick(text: str) -> list[dict]:
        out: list[dict] = []
        for part in text.split(" or "):
            name, _, inside = part.partition("{")
            want = re.findall(r'(\w+)(=~|!=|=)"([^"]*)"', inside)
            out += [labels for n, labels in held if n == name and labels not in out and all(signs[o](labels.get(k, ""), v) for k, o, v in want)]
        return out

    def count(text: str) -> list[tuple[dict, int]]:
        found = re.fullmatch(r"count(?: by \(([^)]*)\))? \((.*)\)", text)
        if found is None:
            return [(labels, 1) for labels in pick(text)]
        groups: dict[tuple, int] = {}
        for labels, _ in count(found[2]):
            key = tuple((k, labels[k]) for k in (found[1] or "").split(", ") if labels.get(k))
            groups[key] = groups.get(key, 0) + 1
        return [(dict(key), n) for key, n in groups.items()]
    return lambda query: [{"metric": labels, "value": [0, str(n)]} for labels, n in count(query)]


def store(*clusters):
    """A store that knows these (cluster, machine) pairs."""
    return knows(*(("kube_node_info", {"node": m, **({"cluster": c} if c else {})}) for c, m in clusters))


def cadvisor(*rows):
    """A store that knows machines from cAdvisor only, under whatever labels the scraping gives them."""
    return knows(*(("machine_memory_bytes", r) for r in rows))


def cluster(*names, total=None):
    """The machines of this cluster."""
    out = stores.Machines(names)
    out.total = total or len(names)
    return out


@pytest.mark.parametrize("rows, part", [
    ([{"instance": "node-1"}], ""), ([{"instance": "node-1:10250"}], ""), ([{"instance": "10.0.0.1:10250"}], ""),
    ([{"instance": "10.0.0.1:10250", "kubernetes_io_hostname": "node-1", "cluster": "a"}, {"instance": "10.0.0.2:10250", "cluster": "b"}], 'cluster="a"'),
    ([{"instance": "node-1", "cluster": "a"}, {"instance": "node-11", "cluster": "b"}], 'cluster="a"')])
def test_machines_without_a_label_of_their_own_name_are_not_another_cluster(rows, part):
    """A Prometheus with cAdvisor and nothing else: whoever set it up chose the labels."""
    assert stores.part_of(cadvisor(*rows), ["node-1"]) == part


def test_several_clusters_by_address_only_are_never_guessed():
    with pytest.raises(stores.NoWay, match="nothing in them says which one is yours"):
        stores.part_of(cadvisor({"instance": "10.0.0.1", "cluster": "a"}, {"instance": "10.0.0.2", "cluster": "b"}), ["node-1"])


def test_the_machines_say_which_part_is_this_cluster():
    two = store(("prod", "ip-10-0-1-1.ec2.internal"), ("staging", "ip-10-0-9-9.ec2.internal"))
    assert stores.part_of(two, ["ip-10-0-9-9.ec2.internal"]) == 'cluster="staging"'
    assert stores.part_of(store(("", "node-1")), ["node-1"]) == ""  # one cluster, and no label for it
    assert stores.part_of(store(), ["node-1"]) == ""  # it knows no machines: nothing can be said


def info(node, **labels):
    return "kube_node_info", {"node": node, **labels}


@pytest.mark.parametrize("series,part", [
    ([info("a1", kube_cluster="x"), info("b1", kube_cluster="y")], 'kube_cluster="x"'),
    ([info("a1", env="prod"), info("b1", env="dev")], 'env="prod"'),  # told apart by where they run
    ([info("a1"), info("b1", cluster="edge")], 'cluster=""'),  # a central one, which has no label for itself
    ([info("a1", cluster="main", location="eu"), info("b1", cluster="main", location="us")], 'location="eu"'),  # as few as are needed
    ([info("a1", cluster="x", cluster_id="1", region="eu"), info("b1", cluster="y", cluster_id="2", region="us")], 'cluster="x"'),
    ([info("ksm", exported_node="a1", cluster="x"), info("ksm2", exported_node="b1", cluster="y")], 'cluster="x"'),  # honor_labels: false
    ([info("a1", instance="ksm-0"), info("a1", instance="ksm-1"), info("a2", instance="ksm-0")], ""),  # two that say the same
    ([("kubelet_node_name", {"node": "a1", "env": "gpu"}), ("kubelet_node_name", {"node": "a2", "env": "cpu"})], ""),  # labels of the machines
    ([info("a1"), ("machine_memory_bytes", {"instance": "b1", "cluster": "y"})], ""),  # one kind of metric at a time
])
def test_which_label_tells_the_clusters_apart(series, part):
    assert stores.part_of(knows(*series), cluster("a1", "a2")) == part


def test_a_store_with_far_more_machines_than_this_cluster_is_not_this_clusters_alone():
    """The label that tells them apart is one nobody here knows."""
    ours, theirs = [info(f"a{i}", kunde="x") for i in range(3)], [info(f"b{i}", kunde="y") for i in range(9)]
    with pytest.raises(stores.NoWay, match="nothing in them says which one is yours"):
        stores.part_of(knows(*ours, *theirs), cluster("a0", "a1", "a2"))
    assert stores.part_of(knows(*ours, *theirs[:2]), cluster("a0", "a1", "a2")) == ""  # machines come and go
    assert stores.part_of(knows(*ours, *theirs), cluster("a0", "a1", "a2", total=12)) == ""  # a big cluster, of which some were listed


def test_a_machine_that_is_told_of_twice_is_one_machine():
    """kube-state-metrics scraped by the operator and by its annotation as well, or in two copies; cAdvisor by two jobs."""
    names = [f"a{i}" for i in range(8)]
    twice = [*(info(n, job="operator") for n in names), *(info("a3", exported_node=n, job="annotated") for n in names)]
    copies = [info(n, instance=f"10.0.0.{i}:8080") for n in names for i in range(3)]
    jobs = [("machine_memory_bytes", {"instance": at, "job": job}) for i, n in enumerate(names) for at, job in ((n, "a"), (f"10.0.0.{i}:10250", "b"))]
    for series in (twice, copies, jobs):
        assert stores.part_of(knows(*series), cluster(*names)) == ""


@pytest.mark.parametrize("known,machines,said", [
    ((("prod", "a1"), ("staging", "b1")), ["c1"], "from another cluster"),
    ((("", "a1"),), ["c1"], "from another cluster"),  # a Prometheus that was set for one cluster, while kubectl is on another
    ((("prod", "a1"), ("staging", "b1")), [], "may not list this cluster's machines"),
    ((("dev-anna", "kind-control-plane"), ("dev-ben", "kind-control-plane")), ["kind-control-plane"], "more than one has machines"),
    ((("", "a1"), ("prod", "a1")), ["a1"], "more than one has machines"),
])
def test_no_number_rather_than_another_clusters(known, machines, said):
    with pytest.raises(stores.NoWay) as no:
        stores.part_of(store(*known), machines)
    assert said in no.value.problem and "SNIFFDOG_PROMETHEUS_ONLY" in no.value.fix


class Pretend:
    """A metrics store on this machine that wants something first, and remembers what it was asked."""

    def __init__(self, wants=lambda headers: True, refuses=(401, b"no"), machines=(), tls=None):
        self.asked, self.sent = [], []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.sent.append(headers)
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("query", [""])[0]
                outer.asked.append(query)
                code, body = refuses if not wants(headers) else (200, json.dumps({"status": "success", "data": {"result": store(*machines)(
                    query) if any(m in query for m in ("kube_node_info", "kubelet_node_name", "machine_memory_bytes", "(up)")) else [{"metric": {}, "value": [0, "1"]}]}}).encode())
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            self.server.handle_error = lambda *a: None  # a client that hangs up over the certificate
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"{'https' if tls else 'http'}://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def pretend():
    made = []

    def make(**kw):
        made.append(Pretend(**kw))
        return made[-1]
    yield make
    for p in made:
        p.server.shutdown()
        p.server.server_close()


def test_every_question_is_limited_wherever_it_comes_from(pretend, monkeypatch):
    p = pretend(machines=(("prod", "a1"), ("staging", "b1")))
    monkeypatch.setattr(stores, "machines", lambda api: ["b1"])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    with P.find_prometheus().client() as http:
        http.get("/api/v1/query", params={"query": "sum(up)"})
        http.get("/api/v1/query", params={"query": "sum(up)"})
    assert p.asked[-2:] == ['sum(up{cluster="staging"})'] * 2 and sum("kube_node_info" in q for q in p.asked) == 2  # found out once
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", '{cluster="prod"}')
    with P.find_prometheus().client() as http:
        http.get("/api/v1/query", params={"query": "up"})
    assert p.asked[-1] == 'up{cluster="prod"}'


def test_metrics_of_another_cluster_are_refused_with_a_sentence(pretend, monkeypatch):
    p = pretend(machines=(("", "a1"),))
    monkeypatch.setattr(stores, "machines", lambda api: ["b1"])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    problem, fix = P.trouble(P.find_prometheus())
    assert problem.startswith("These metrics are from another cluster") and "sniffdog connect" in fix


def test_without_any_machines_it_matters_whether_there_are_several_clusters():
    def part(*up):
        return stores.part_of(knows(up=[{"instance": str(i), **labels} for i, labels in enumerate(up)]), ["a1"])
    prod, staging = {"cluster": "prod"}, {"cluster": "staging"}
    assert part(prod, prod) == part(prod, {}) == part() == ""
    assert part({}, {}, {}, {"cluster": "redis-a"}, {"cluster": "redis-b"}) == ""  # an app's own word for something else
    with pytest.raises(stores.NoWay, match="nothing in them says which one is yours") as no:
        part({}, prod, staging)
    assert 'cluster="prod"' in no.value.fix


def test_google_names_the_part_after_the_cluster():
    def never(*a):
        pytest.fail("no question is needed")
    assert stores.Way(GOOGLE, never, never, "gke_shop-prod_europe-west1-b_main")._part() == 'cluster="main",location="europe-west1-b"'
    assert stores._googles_name(AZURE, "gke_a_b_c") == stores._googles_name(GOOGLE, "renamed") == ""


@pytest.mark.parametrize("code,said", [(422, "did not say which clusters they are from (HTTP 422)"), (503, "(HTTP 503)"), (401, "asks for a login"),
                                       (404, "does not answer like a Prometheus (HTTP 404)")])
def test_a_store_that_does_not_say_which_clusters_it_has_gives_no_number(pretend, monkeypatch, code, said):
    p = pretend(wants=lambda h: False, refuses=(code, b"no"))
    monkeypatch.setattr(stores, "machines", lambda api: ["a1"])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    problem, fix = P.trouble(P.find_prometheus())
    assert said in problem and ("SNIFFDOG_PROMETHEUS_ONLY" in fix) == (code in (422, 503))
    assert ("vector(1)" in p.asked) == (code in (401, 404))


def test_a_store_that_answers_oddly_is_no_crash(pretend, monkeypatch):
    p = pretend(refuses=(422, json.dumps({"status": "error", "error": "query processing would load too many samples"}).encode()), wants=lambda h: False)
    monkeypatch.setattr(stores, "machines", lambda api: cluster("a1"))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    problem, fix = P.trouble(P.find_prometheus())
    assert problem == "The metrics store refuses what Sniffdog asks: query processing would load too many samples" and "SNIFFDOG_PROMETHEUS_ONLY" in fix
    assert stores.part_of(lambda query: [{"metric": {"pod": "x"}, "value": [0, "0.5"]}], cluster("a1")) == ""  # the same to every question


@pytest.mark.parametrize("written,means", [
    ('cluster="prod"', 'cluster="prod"'), ("cluster=prod", 'cluster="prod"'), ('{cluster="prod", location=~"eu-.*"}', 'cluster="prod",location=~"eu-.*"'),
    ('cluster="a,b"', 'cluster="a,b"'), ("", "")])
def test_the_part_as_people_write_it(monkeypatch, written, means):
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", written)  # a shell eats the quotes of cluster="prod"
    part = stores.Way("x", list, list)._part()
    assert part == means and stores.only("up{a=\"b\"}", part) == (f'up{{{means},a="b"}}' if means else 'up{a="b"}')


def test_a_part_that_is_none_is_said(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", "prod")
    with pytest.raises(stores.NoWay, match="SNIFFDOG_PROMETHEUS_ONLY says prod, which is no label with a value"):
        stores.Way("x", list, list)._part()


def test_the_reason_is_said_once_and_reaches_whoever_asks_for_a_number(pretend, monkeypatch, caplog):
    import asyncio

    p = pretend(machines=(("prod", "a1"), ("staging", "b1")))
    monkeypatch.setattr(stores, "machines", lambda api: [])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)

    async def ask():
        source = P.find_prometheus().source()
        read = [await source.read("k8s/shop/checkout", m) for m in ("memory_usage", "error_rate", "p99_latency")]
        why = [await source.lacks("k8s/shop/checkout", m) for m in ("memory_usage", "error_rate")]
        await source.aclose()
        return read, why
    read, why = asyncio.run(ask())
    assert read == [None] * 3 and len([r for r in caplog.records if "several clusters" in r.getMessage()]) == 1
    assert why[0] == why[1] and "can't tell which part is its own" in why[0][0] and 'SNIFFDOG_PROMETHEUS_ONLY, for example cluster="prod"' in why[0][1]


# ── logins ───────────────────────────────────────────────────────────────────

def asked(url, monkeypatch, says, answers=(200,)):
    """The headers a store at this address gets, with the cloud's command line pretended."""
    ran, sent, left = [], [], list(answers)
    monkeypatch.setattr(stores, "_cli", lambda cmd, cloud, login: ran.append(cmd) or says(len(ran)))

    def answer(request):
        sent.append(httpx.Request(request.method, request.url, headers=dict(request.headers)))  # as it was sent this time
        return httpx.Response(left.pop(0) if left else 200, json={"status": "success", "data": {"result": []}})
    with httpx.Client(base_url=url, transport=httpx.MockTransport(answer), auth=stores.Login()) as client:
        client.get("/api/v1/query", params={"query": 'up{a="b c+d"}'})
        client.get("/api/v1/query", params={"query": "up"})
    return ran, sent


def test_googles_and_azures_login_is_that_of_their_command_line(monkeypatch):
    ran, sent = asked(GOOGLE, monkeypatch, lambda n: f"token-{n}")
    assert ran == [["gcloud", "auth", "print-access-token"]]  # once, for both questions
    assert [r.headers["authorization"] for r in sent] == ["Bearer token-1"] * 2 and sent[0].url.path.endswith("/prometheus/api/v1/query")
    ran, sent = asked(AZURE, monkeypatch, lambda n: json.dumps({"accessToken": f"az-{n}", "expires_on": 4102444800}))
    assert "https://prometheus.monitor.azure.com" in ran[0] and sent[0].headers["authorization"] == "Bearer az-1"


def test_a_login_that_ended_is_renewed_once(monkeypatch):
    ran, sent = asked(GOOGLE, monkeypatch, lambda n: f"token-{n}", answers=(401, 200, 200))
    assert len(ran) == 2 and [r.headers["authorization"][-1] for r in sent] == ["1", "2", "2"]


def test_amazons_requests_are_signed_as_its_own_library_signs_them(monkeypatch):
    keys = stores.AwsKeys("AKID", "se/cret", "tok/en+=")
    url = httpx.URL(AMAZON + "/api/v1/query", params={"query": 'sum(rate(x{a=~"5..|b c"}[2m])) or 0 * y', "time": "1.5"})
    url = url.copy_with(query=stores._spelled_out(url).encode())
    assert stores.signed("GET", url, keys, "eu-west-1", "aps", now=1798074123.0)["authorization"].endswith(
        "SignedHeaders=host;x-amz-date;x-amz-security-token, Signature=a8d75ee1c95398e6df93bd5ed6a9d994dcc9327b0982fd2d330872b7eccc9331")  # computed with botocore
    ran, sent = asked(AMAZON, monkeypatch, lambda n: json.dumps({"AccessKeyId": "AKID", "SecretAccessKey": "s", "SessionToken": "t"}))
    assert sent[0].headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/") and "/eu-west-1/aps/aws4_request" in sent[0].headers["authorization"]
    assert sent[0].headers["x-amz-security-token"] == "t" and dict(sent[0].url.params) == {"query": 'up{a="b c+d"}'} and len(ran) == 1


def test_a_long_question_in_a_body_is_limited_and_signed_too(monkeypatch):
    keys, sent = stores.AwsKeys("AKID", "se/cret", "tok/en+="), []
    body, kind = b"query=sum%28up%29+or+vector%280%29&time=1.5", "application/x-www-form-urlencoded"
    url = httpx.URL(AMAZON + "/api/v1/query")
    assert stores.signed("POST", url, keys, "eu-west-1", "aps", body, now=1798074123.0, kind=kind)["authorization"].endswith(
        "SignedHeaders=content-type;host;x-amz-date;x-amz-security-token, Signature=6d3f431989ad1900f3de8434953de9a266ebc3627533b8fdea1c65aa2f2b8538")  # computed with botocore
    monkeypatch.setattr(stores, "_cli", lambda *a: json.dumps({"AccessKeyId": "AKID", "SecretAccessKey": "s"}))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", "cluster=prod")

    def answer(request):
        sent.append((request.content, dict(request.headers)))
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})
    with httpx.Client(base_url=AMAZON, transport=httpx.MockTransport(answer), auth=stores.Way(AMAZON, list, list)) as client:
        client.post("/api/v1/query", data={"query": "sum(up)", "time": "1.5"})
    content, headers = sent[0]
    assert dict(httpx.QueryParams(content.decode())) == {"query": 'sum(up{cluster="prod"})', "time": "1.5"} and headers["content-length"] == str(len(content))
    assert "content-type;host;x-amz-date" in headers["authorization"]


def test_without_a_login_it_says_which_one(monkeypatch):
    monkeypatch.setattr(stores.programs, "find", lambda name, path=None: None)
    with pytest.raises(stores.NoWay) as no:
        stores.google_token()
    assert "not installed here" in no.value.problem and "gcloud auth login" in no.value.fix
    monkeypatch.setattr(stores.programs, "find", lambda name, path=None: name)
    monkeypatch.setattr(stores.programs, "run", lambda *a, **k: NS(returncode=1, stdout="", stderr="token expired: SECRET"))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", AZURE)
    monkeypatch.setattr(stores, "machines", lambda api: [])
    problem, fix = P.trouble(P.find_prometheus())
    assert "not logged in there any more" in problem and "az login" in fix and "SECRET" not in problem + fix


def basic(user, password):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def test_a_user_and_password_from_the_environment_or_the_address(pretend, monkeypatch):
    p = pretend(wants=lambda h: h.get("authorization") == basic("1234", "glc_x"))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    assert "asks for a login" in P.trouble(P.find_prometheus())[0]
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_USER", "1234")
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_PASSWORD", "glc_x")
    assert P.trouble(P.find_prometheus()) is None
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_USER")
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url.replace("//", "//1234:glc_x@"))
    found = P.find_prometheus()
    P.forget_prometheus()
    assert P.trouble(found) is None and "glc_x" not in found.label


def test_a_token_somebody_set_goes_before_a_clouds_own_login_and_none_goes_over_plain_http(monkeypatch):
    monkeypatch.setattr(stores, "_cli", lambda *a: pytest.fail("no command line is needed"))
    request = httpx.Request("GET", GOOGLE + "/api/v1/query", headers={"Authorization": "Bearer mine"})
    assert stores.log_in(request) is False and request.headers["authorization"] == "Bearer mine"
    for url in (GOOGLE, AMAZON, AZURE):
        plain = httpx.Request("GET", url.replace("https:", "http:"))
        stores.log_in(plain)
        assert "authorization" not in plain.headers


@pytest.mark.parametrize("login,profile", [
    ({"args": ["eks", "get-token", "--cluster-name", "a", "--profile", "acme-prod"]}, "acme-prod"),
    ({"args": ["eks", "get-token"], "env": [{"name": "AWS_PROFILE", "value": "acme-dev"}]}, "acme-dev"), ({"args": ["eks", "get-token"]}, "")])
def test_amazons_keys_are_those_of_the_clusters_own_account(monkeypatch, tmp_path, login, profile):
    import yaml

    for name in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "config"
    config.write_text(yaml.safe_dump({"contexts": [{"name": "prod", "context": {"user": "u", "cluster": "c"}}], "users": [
        {"name": "other", "user": {"exec": {"args": ["--profile", "wrong"]}}}, {"name": "u", "user": {"exec": {"command": "aws", **login}}}]}), encoding="utf-8")
    monkeypatch.setenv("KUBECONFIG", str(config))
    monkeypatch.setattr(kube, "current_context", lambda *a: "prod")
    ran = []
    monkeypatch.setattr(stores, "_cli", lambda cmd, cloud, how: ran.append((cmd, how)) or '{"AccessKeyId": "A", "SecretAccessKey": "s"}')
    assert stores.aws_keys().key == "A" and stores.aws_profile() == profile
    assert (ran[0][0][-2:] == ["--profile", profile]) == bool(profile) and ran[0][1] == f"aws sso login{f' --profile {profile}' if profile else ''}"
    monkeypatch.setenv("AWS_PROFILE", "theirs")
    assert stores.aws_profile() == ""  # the command line reads that itself


@pytest.mark.parametrize("url,role", [(GOOGLE, "roles/monitoring.viewer"), (AMAZON, "aps:QueryMetrics"), (AZURE, "Monitoring Data Reader")])
def test_a_login_without_the_right_to_read_hears_which_one_it_needs(monkeypatch, url, role):
    monkeypatch.setattr(stores, "_cli", lambda *a: '{"accessToken": "t", "AccessKeyId": "A", "SecretAccessKey": "s"}')
    endpoint = P.PromEndpoint(label=stores.name(url), url=url)
    answer = httpx.MockTransport(lambda request: httpx.Response(403, text="Forbidden"))
    monkeypatch.setattr(P.PromEndpoint, "client", lambda self, timeout=0: httpx.Client(base_url=url, transport=answer, auth=stores.Login()))
    problem, fix = P.trouble(endpoint)
    assert "does not show its metrics to your login (HTTP 403)" in problem and role in fix


def test_a_command_line_that_says_something_else_is_no_crash(monkeypatch):
    monkeypatch.setattr(stores, "_cli", lambda *a: "Updating to the newest version...")
    for ask in (stores.azure_token, stores.aws_keys):
        with pytest.raises(stores.NoWay, match="answered without a login"):
            ask()


@pytest.mark.parametrize("written,address,user,password", [
    ("https://bob:s3cretpw@prom.corp/x", "https://prom.corp/x", "bob", "s3cretpw"),
    ("https://bob:s3@cret/pw@prom.corp:9090", "https://prom.corp:9090", "bob", "s3@cret/pw"),  # as it is, which no address may be
    ("https://bob:12/s3cret@prom.corp/x", "https://prom.corp/x", "bob", "12/s3cret"),
    ("https://bob:s3#cret?pw@prom.corp", "https://prom.corp", "bob", "s3#cret?pw"),
    ("https://b%40b:p%2Fw@prom.corp", "https://prom.corp", "b@b", "p/w"), ("bob:s3cretpw@prom.corp:9090", "prom.corp:9090", "bob", "s3cretpw"),
    ("https://bob@prom.corp", "https://prom.corp", "bob", "")])
def test_everything_before_the_last_at_is_the_login(written, address, user, password):
    assert stores.split_login(written) == (address, {"user": user, "password": password})


@pytest.mark.parametrize("url", ["https://prom.corp/a/b", "http://127.0.0.1:9090", "http://[::1]:9090/x", "https://gateway/team@corp/prometheus", ""])
def test_an_address_without_a_login_stays_as_it_is(url):
    assert stores.split_login(url) == (url, None)


@pytest.mark.parametrize("written", ["http://bob:s3cretpw@{}", "http://bob:s3%40cretpw@{}", "http://bob:s3@cretpw@{}", "http://bob:s3/cretpw@{}"])
def test_a_login_in_the_address_is_used_and_seen_by_nobody(pretend, monkeypatch, caplog, capsys, tmp_path, written):
    """Found in a review: a query that failed was logged with the whole address, by httpx as well."""
    import asyncio
    import logging

    from sniffdog import connect, doctor

    caplog.set_level(logging.DEBUG)  # everybody's, httpx' and httpcore's too
    monkeypatch.setattr(stores, "machines", lambda api: [])
    password = "s3cretpw" if "%" not in written and "@c" not in written and "/c" not in written else "s3@cretpw" if "/c" not in written else "s3/cretpw"
    p = pretend(wants=lambda h: h.get("authorization") == basic("bob", password))
    refusing = pretend(wants=lambda h: False, refuses=(500, b"no"))
    for store in (p, refusing):
        monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", written.format(store.url.removeprefix("http://")))
        found = P.find_prometheus()
        said = [P.trouble(found), repr(found), str(vars(found)), found.words, str(doctor.check_metrics(None))]

        async def ask(source):
            read = [await source.read("k8s/shop/checkout", m) for m in ("memory_usage", "error_rate")]
            read.append(await source.lacks("k8s/shop/checkout", "error_rate"))
            await source.aclose()
            return read
        said += [asyncio.run(ask(found.source())), asyncio.run(ask(P.PrometheusMetricSource.from_env()))]
        assert (P.trouble(found) is None) == (store is p)
        monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", "")  # nothing is asked first: the query itself fails
        said.append(asyncio.run(ask(found.source())))
        with found.client() as http:
            http.get("/api/v1/query", params={"query": "up"})
        monkeypatch.delenv("SNIFFDOG_PROMETHEUS_ONLY")
        connect.keep_metrics({"url": os.environ["SNIFFDOG_PROMETHEUS_URL"]})
        seen = [str(said), caplog.text, *capsys.readouterr(), *(f.read_text("utf-8", "replace") for f in tmp_path.rglob("*") if f.is_file())]
        assert "127.0.0.1" in caplog.text and not any("cretpw" in text or "bob" in text for text in seen)
    assert "prometheus query failed" in caplog.text and "HTTP Request: GET http://127.0.0.1" in caplog.text


def test_what_is_no_address_is_said_and_no_crash(monkeypatch):
    monkeypatch.setattr(stores, "machines", lambda api: [])
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", "http://prom.corp:ninety")
    problem, fix = P.trouble(P.find_prometheus())
    assert "http://prom.corp:ninety can't be reached" in problem and "SNIFFDOG_PROMETHEUS_URL" in fix


# ── in the cluster under other names ─────────────────────────────────────────

def service(namespace, name, port, port_name="http", **labels):
    return {"metadata": {"namespace": namespace, "name": name, "labels": labels}, "spec": {"clusterIP": "10.0.0.1", "ports": [{"name": port_name, "port": port}]}}


def test_what_speaks_prometheus_under_another_name_is_found_with_its_path():
    items = [service("m", "vmselect-main", 8481), service("m", "vmsingle-vmks", 8429), service("m", "vmagent-vmks", 8429), service("m", "thanos-query-frontend", 9090),
             service("m", "thanos-store", 10902), service("m", "mimir-gateway", 80), service("m", "mimir-distributor", 8080), service("m", "cortex-nginx", 80),
             service("m", "metrics", 8428, **{"app.kubernetes.io/name": "victoria-metrics-single"})]
    assert [(name, port, path, kind) for _, name, port, path, kind in stores.others(items)] == [
        ("metrics", 8428, "", "VictoriaMetrics"), ("vmsingle-vmks", 8429, "", "VictoriaMetrics"), ("vmselect-main", 8481, "/select/0/prometheus", "VictoriaMetrics"),
        ("thanos-query-frontend", 9090, "", "Thanos"), ("mimir-gateway", 80, "/prometheus", "Mimir"), ("cortex-nginx", 80, "/prometheus", "Cortex")]


def test_a_prometheus_of_its_own_goes_first_and_the_path_is_asked(monkeypatch):
    items, asked_at = [service("m", "mimir-gateway", 80), service("m", "prometheus-server", 80)], []
    monkeypatch.setattr(kube, "get_json", lambda api, path, *a, **k: {"items": items if "services" in path else []})

    def request(api, method, path, **k):
        asked_at.append(path)
        return (200, b'{"status":"success","data":{"result":[]}}') if "mimir" in path else (503, b'{"kind":"Status","code":503}')
    monkeypatch.setattr(kube, "request", request)
    found = P.find_prometheus(NS())
    assert found.label == "Mimir m/mimir-gateway (found in the cluster)" and "prometheus-server" in [p for p in asked_at if "/services/" in p][0]
    assert asked_at[-1] == "/api/v1/namespaces/m/services/mimir-gateway:80/proxy/prometheus/api/v1/query"


def in_cluster(monkeypatch, answer, nodes=("a1",)):
    """A cluster with a Service monitoring/prometheus-server; ``answer(query)`` is (status, body) or the rows it finds."""
    asked = []

    def request(api, method, path, params=None, **k):
        if path.startswith("/api/v1/nodes"):
            return 200, json.dumps({"metadata": {}, "items": [{"metadata": {"name": n}} for n in nodes]}).encode()
        asked.append(dict(params or {}).get("query", ""))
        said = answer(asked[-1])
        return said if isinstance(said, tuple) else (200, json.dumps({"status": "success", "data": {"result": said}}).encode())
    monkeypatch.setattr(kube, "get_json", lambda api, path, *a, **k: {"items": [service("monitoring", "prometheus-server", 80)] if "services" in path else []})
    monkeypatch.setattr(kube, "request", request)
    return asked


@pytest.mark.parametrize("series,limited", [
    ((info("a1", cluster="hub"), info("b1", cluster="edge")), 'sum(up{cluster="hub"})'), ((info("a1"),), "sum(up)"),
    ((("machine_memory_bytes", {"instance": "10.0.0.1:10250"}),), "sum(up)"), ((), "sum(up)")])
def test_a_prometheus_in_the_cluster_is_checked_like_any_other(monkeypatch, series, limited):
    """Found in a review: a central one, with the metrics of many clusters, is often called just that."""
    asked = in_cluster(monkeypatch, lambda q: knows(*series)(q) if q.startswith("count by") else [{"metric": {}, "value": [0, "1"]}])
    found = P.find_prometheus(NS())
    assert found.label == "monitoring/prometheus-server (found in the cluster)"
    with found.client() as http:
        http.get("/api/v1/query", params={"query": "sum(up)"})
    assert asked[-1] == limited


def test_a_central_prometheus_without_this_cluster_is_not_taken(monkeypatch):
    in_cluster(monkeypatch, lambda q: knows(info("b1", cluster="edge"))(q) if q.startswith("count by") else [])
    assert P.find_prometheus(NS()) is None and "from another cluster" in P.why_none()[0]
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_ONLY", "")  # somebody knows better
    P.forget_prometheus()
    assert P.find_prometheus(NS()) is not None


def test_what_the_api_server_says_itself_is_still_said(monkeypatch):
    in_cluster(monkeypatch, lambda q: (503, b'{"kind": "Status", "code": 503, "message": "no endpoints available"}'))
    assert P.find_prometheus(NS()) is None and "no running pod behind it" in P.why_none()[0]
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_TOKEN", "t")  # the way through the API server has the cluster's own login, over TLS
    in_cluster(monkeypatch, lambda q: knows(info("a1"))(q) if q.startswith("count by") else [])
    P.forget_prometheus()
    assert P.find_prometheus(NS()) is not None


def test_openshifts_own_metrics_take_the_login_somebody_has(monkeypatch):
    api = NS(update_params_for_auth=lambda headers, q, auth: headers.update(authorization="Bearer sha256~x"))
    monkeypatch.setattr(kube, "get_json", lambda a, path, *k: {"spec": {"host": "thanos-querier.apps.example.com"}})
    assert stores.openshift(api) == ("https://thanos-querier.apps.example.com", {"Authorization": "Bearer sha256~x"})
    # its certificate is usually its own: that is said, and not "there is none"
    monkeypatch.setattr(kube, "get_json", lambda a, path, *k: {"spec": {"host": "thanos-querier.apps.example.com"}} if "route" in path else {"items": []})
    monkeypatch.setattr(P, "trouble", lambda endpoint, timeout=0: ("OpenShift monitoring has a certificate that this machine does not trust.", "x"))
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "c1")
    P.remember(P.PromService("openshift-monitoring", "thanos-querier", 443, "https://thanos-querier.apps.example.com", "OpenShift"), by="person")
    assert P.find_prometheus(api) is None and "does not trust" in P.why_none()[0]
    api.update_params_for_auth = lambda headers, q, auth: None  # a certificate instead of a token
    assert stores.openshift(api) is None


# ── sniffdog connect ─────────────────────────────────────────────────────────

def test_the_clouds_own_stores_are_offered(monkeypatch):
    says = {"aws": json.dumps({"workspaces": [{"alias": "shop", "workspaceId": "ws-1", "status": {"statusCode": "ACTIVE"}}, {"workspaceId": "ws-2", "status": {"statusCode": "DELETING"}}]}),
            "az": json.dumps([{"name": "shop", "metrics": {"prometheusQueryEndpoint": AZURE}}])}
    monkeypatch.setattr(stores, "_cli", lambda cmd, *a: says[cmd[0]])
    assert [s.url for s in stores.in_the_cloud("gke_shop-prod_europe-west1_main", "https://34.1.2.3")] == [GOOGLE]
    assert [(s.label, s.url) for s in stores.in_the_cloud("prod", "https://ABC.gr7.eu-west-1.eks.amazonaws.com")] == [("Amazon Managed Prometheus shop (eu-west-1)", AMAZON)]
    assert [s.url for s in stores.in_the_cloud("prod", "https://shop-dns-1a2b.hcp.eastus.azmk8s.io:443")] == [AZURE]
    assert stores.in_the_cloud("kind-dev", "https://127.0.0.1:6443") == []


@pytest.fixture
def keychain(monkeypatch):
    from sniffdog import llm

    kept = {}
    monkeypatch.setattr(llm, "_system_keyring", lambda: NS(set_password=lambda s, k, v: kept.__setitem__(k, v), get_password=lambda s, k: kept.get(k),
                                                          delete_password=lambda s, k: kept.pop(k)))
    return kept


def typed(monkeypatch, *answers):
    from sniffdog import connect_cli

    left, shown = list(answers), []
    monkeypatch.setattr(connect_cli.typer, "prompt", lambda text, **kw: shown.append((text, kw.get("hide_input", False))) or left.pop(0))
    return shown


def test_a_login_is_asked_for_only_when_it_is_needed_and_goes_to_the_keychain(pretend, monkeypatch, keychain, tmp_path):
    from sniffdog import connect, connect_cli, kit

    monkeypatch.setattr(stores, "machines", lambda api: [])
    p = pretend(wants=lambda h: h.get("authorization") == basic("1234", "glc_right"))
    shown = typed(monkeypatch, "1234", "glc_wrong", "1234", "glc_right")
    assert connect_cli._measure_at(kit.console(), p.url) == f"metrics from {p.url}"
    assert ("Password or token", True) in shown  # never on the screen
    assert json.loads(keychain[f"metrics {p.url}"]) == {"user": "1234", "password": "glc_right"}
    files = "".join(f.read_text("utf-8") for f in tmp_path.rglob("*.json"))
    assert p.url in files and "glc_" not in files
    assert connect.saved()["metrics"] == {"gke_shop-prod_europe-west1_main": {"url": p.url}}
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    connect._OURS.clear()
    connect.apply_saved()  # the next command
    assert P.trouble(P.find_prometheus()) is None
    monkeypatch.setattr(kube, "current_context", lambda *a: "kind-dev")
    connect.start_over()  # on another cluster these are not its metrics
    assert P._configured() is None


def test_a_login_that_is_not_accepted_is_not_kept(pretend, monkeypatch, keychain):
    from sniffdog import connect, connect_cli, kit

    monkeypatch.setattr(stores, "machines", lambda api: [])
    p = pretend(wants=lambda h: False)
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", "http://theirs:9090")
    typed(monkeypatch, *["", "token"] * 5)
    assert connect_cli._measure_at(kit.console(), p.url) == "" and keychain == {} and "metrics" not in connect.saved()
    assert os.environ["SNIFFDOG_PROMETHEUS_URL"] == "http://theirs:9090" and connect._OURS == {}  # as the person had set it


@pytest.mark.parametrize("keyring", [None, "locked"])
def test_without_a_keychain_a_login_is_written_nowhere(pretend, monkeypatch, tmp_path, capsys, keyring):
    from sniffdog import connect, connect_cli, kit, llm

    def locked(*a):
        raise RuntimeError("locked")
    monkeypatch.setattr(llm, "_system_keyring", lambda: keyring and NS(set_password=locked, get_password=locked, delete_password=locked))
    monkeypatch.setattr(stores, "machines", lambda api: [])
    monkeypatch.setattr(connect, "_THIS_TIME", {})
    p = pretend(wants=lambda h: h.get("authorization") == "Bearer glc_secret")
    typed(monkeypatch, "", "glc_secret")
    assert connect_cli._measure_at(kit.console(), p.url)
    said = " ".join(capsys.readouterr().out.split())
    assert "keychain can't keep the login" in said and "SNIFFDOG_PROMETHEUS_TOKEN" in said and "glc_" not in said
    assert P.trouble(P.find_prometheus()) is None  # for as long as this runs
    assert all("glc_" not in f.read_text("utf-8", "replace") for f in tmp_path.rglob("*") if f.is_file())


def test_a_login_typed_into_the_address_is_not_kept_with_it(pretend, monkeypatch, keychain, tmp_path, capsys):
    from sniffdog import connect, connect_cli, kit

    monkeypatch.setattr(stores, "machines", lambda api: [])
    p = pretend(wants=lambda h: h.get("authorization") == basic("anna", "p@ss/word"))
    said = connect_cli._measure_at(kit.console(), p.url.replace("//", "//anna:p%40ss%2Fword@"))
    assert said == f"metrics from {p.url}" and "word" not in capsys.readouterr().out
    assert connect.saved()["metrics"]["gke_shop-prod_europe-west1_main"] == {"url": p.url}
    assert json.loads(keychain[f"metrics {p.url}"]) == {"user": "anna", "password": "p@ss/word"}


HERE_ONLY = ("http://localhost:9090", "http://127.0.0.1:9090", "http://127.8.8.8", "http://[::1]:9090", "http://prom.localhost", "https://prom.corp")


@pytest.mark.parametrize("url,open_", [*((u, False) for u in HERE_ONLY), ("http://prom.corp", True), ("http://10.0.0.7:9090", True),
                                       ("http://localhost.corp", True), ("http://host.docker.internal:9090", True)])
def test_plain_http_to_another_machine_can_be_read_on_the_way(url, open_):
    assert stores.in_the_open(url) == open_


def test_a_login_is_for_one_scheme_host_and_port(monkeypatch, keychain):
    """Found in a review: what was typed for https://prom.corp was also sent to http://prom.corp:9090."""
    from sniffdog import connect

    assert connect.keep_login("https://prom.corp/prometheus", {"token": "TOPSECRET"}) and list(keychain) == ["metrics https://prom.corp:443"]

    def sent(url):
        request = httpx.Request("GET", url + "/api/v1/query?query=up")
        stores.log_in(request)
        return request.headers.get("authorization")
    assert sent("https://prom.corp") == sent("https://PROM.corp:443/other") == "Bearer TOPSECRET"
    for other in ("http://prom.corp:9090", "http://prom.corp", "http://prom.corp:443", "https://prom.corp:8443", "https://a.prom.corp", "https://prom.corp.evil"):
        assert sent(other) is None, other


@pytest.fixture
def as_if_far_away(monkeypatch):
    """The pretended stores are on this machine; here they count as somewhere else."""
    monkeypatch.setattr(stores, "machines", lambda api: [])
    monkeypatch.setattr(stores, "in_the_open", lambda url: url.startswith("http:"))


def test_connect_asks_before_a_login_goes_over_plain_http(pretend, monkeypatch, keychain, as_if_far_away):
    from sniffdog import connect, connect_cli, kit

    p, asked = pretend(wants=lambda h: h.get("authorization") == basic("anna", "pw")), []
    monkeypatch.setattr(connect_cli.typer, "confirm", lambda text, default: asked.append((text, default)) or answers.pop(0))
    typed(monkeypatch, "anna", "pw", "anna", "pw")
    with_login = p.url.replace("//", "//anna:pw@")
    for url in (p.url, with_login):
        answers = [False]
        assert connect_cli._measure_at(kit.console(), url) == "" and not answers
        assert connect_cli._measure_at(kit.console(), url, quiet=True) == "" and keychain == {}  # nobody to ask
    assert not any("authorization" in h for h in p.sent) and "metrics" not in connect.saved()
    for url in (p.url, with_login):
        answers = [True]
        assert connect_cli._measure_at(kit.console(), url) and connect.saved()["metrics"]["gke_shop-prod_europe-west1_main"] == {"url": p.url, "open": True}
    assert {a for a in asked} == {("This address is plain http, so others can read the login on the way. Send it anyway?", False)}
    monkeypatch.setattr(connect, "_FINE", set())
    connect.start_over()  # the next command remembers the answer, and so does one that it starts
    assert P.trouble(P.find_prometheus()) is None
    monkeypatch.setattr(connect, "_OURS", {"SNIFFDOG_PROMETHEUS_URL": p.url})
    assert P.trouble(P.find_prometheus()) is None


def test_a_login_that_nobody_allowed_in_the_open_is_not_sent_and_that_is_said(pretend, monkeypatch, keychain, as_if_far_away):
    from sniffdog import connect, connect_cli, kit

    p = pretend(wants=lambda h: h.get("authorization") == "Bearer t")
    connect.keep_metrics({"url": p.url})
    connect.apply_saved()
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_TOKEN", "t")
    problem, fix = P.trouble(P.find_prometheus())
    assert problem == f"The login for {p.url} was not sent: the address is plain http, so others could read it on the way." and "sniffdog connect" in fix
    assert not any("authorization" in h for h in p.sent)
    monkeypatch.setattr(connect_cli.typer, "confirm", lambda text, default: True)
    assert connect_cli._measure_at(kit.console(), p.url) and p.sent[-1]["authorization"] == "Bearer t"


def test_an_address_set_by_hand_is_used_as_it_is_and_doctor_says_what_that_means(pretend, monkeypatch, keychain, as_if_far_away):
    from sniffdog import doctor

    p = pretend(wants=lambda h: h.get("authorization") == basic("bob", "pw"))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url.replace("//", "//bob:pw@"))
    check = doctor.check_metrics(None)
    assert check.ok and "The login for it goes over plain http, so others can read it on the way." in check.more
    monkeypatch.setattr(stores, "in_the_open", lambda url: False)
    assert "plain http" not in doctor.check_metrics(None).more


def test_a_login_from_the_environment_stays_with_its_own_address(pretend, monkeypatch, keychain):
    from sniffdog import connect_cli, kit

    monkeypatch.setattr(stores, "machines", lambda api: [])
    other = pretend(wants=lambda h: h.get("authorization") == "Bearer mine-for-this-one")
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", "https://prom.corp")
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_TOKEN", "for-prom-corp")
    typed(monkeypatch, *["", "wrong"] * 5)
    assert connect_cli._measure_at(kit.console(), other.url) == "" and os.environ["SNIFFDOG_PROMETHEUS_TOKEN"] == "for-prom-corp"
    typed(monkeypatch, "", "mine-for-this-one")
    assert connect_cli._measure_at(kit.console(), other.url)
    assert not any("for-prom-corp" in str(h) for h in other.sent)


def test_a_companys_own_certificate(pretend, monkeypatch, keychain, tmp_path):
    from sniffdog import connect, connect_cli, kit

    from .pretend import _certificate

    monkeypatch.setattr(stores, "machines", lambda api: [])
    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    ours.mkdir(), theirs.mkdir()
    ca, key = _certificate(ours)
    p = pretend(tls=(ca, key))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", p.url)
    problem, fix = P.trouble(P.find_prometheus())
    assert "a certificate that this machine does not trust" in problem and "Set SNIFFDOG_PROMETHEUS_CA to the file" in fix
    for wrong in (_certificate(theirs)[0], str(tmp_path / "nothing.pem")):
        monkeypatch.setenv("SNIFFDOG_PROMETHEUS_CA", wrong)
        problem, fix = P.trouble(P.find_prometheus())
        assert "does not trust" in problem and f"Check that {wrong} (SNIFFDOG_PROMETHEUS_CA)" in fix
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_CA", ca)
    assert P.trouble(P.find_prometheus()) is None
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_CA")
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL")
    typed(monkeypatch, f'"{ca}"')  # as Windows copies a path
    assert connect_cli._measure_at(kit.console(), p.url)
    connect.start_over()  # the next command
    assert os.environ["SNIFFDOG_PROMETHEUS_CA"] == ca and P.trouble(P.find_prometheus()) is None


def test_a_tenant_is_asked_for_and_kept(pretend, monkeypatch, keychain):
    from sniffdog import connect, connect_cli, kit

    monkeypatch.setattr(stores, "machines", lambda api: [])
    p = pretend(wants=lambda h: h.get("x-scope-orgid") == "team-a", refuses=(401, b"no org id"))
    typed(monkeypatch, "team-a")
    assert connect_cli._measure_at(kit.console(), p.url)
    assert connect.saved()["metrics"]["gke_shop-prod_europe-west1_main"] == {"url": p.url, "headers": "X-Scope-OrgID=team-a"}


def test_a_tenant_in_the_cluster_and_the_way_back(pretend, monkeypatch, keychain):
    """Mimir as its chart sets it up: found by itself, and it wants to know whose metrics."""
    from sniffdog import cli, connect, connect_cli, kit

    def request(api, method, path, more_headers=None, **k):
        if "mimir" not in path:
            return 404, b"{}"
        return (200, b'{"status":"success","data":{"result":[]}}') if "team-a" in str(more_headers) else (401, b"no org id")
    monkeypatch.setattr(kube, "api_client", lambda *a, **k: NS())
    monkeypatch.setattr(kube, "get_json", lambda api, path, *a, **k: {"items": [service("m", "mimir-gateway", 80)] if "services" in path else []})
    monkeypatch.setattr(kube, "request", request)
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "c1")
    assert P.find_prometheus() is None and "several tenants" in P.why_none()[0]
    found = connect.Found(clusters=[connect.Cluster("a", "k", "https://x", True, current=True)], metrics_problem=P.why_none()[0])
    shown = typed(monkeypatch, "team-a")
    assert connect_cli.choose_metrics(kit.console(), found, True) == "metrics from Mimir m/mimir-gateway (found in the cluster)"
    assert shown == [("The metrics at m/mimir-gateway belong to several tenants. Yours", False)]
    assert connect.saved()["metrics"] == {"gke_shop-prod_europe-west1_main": {"headers": "X-Scope-OrgID=team-a"}}
    connect.start_over()
    assert P.find_prometheus() is not None and "SNIFFDOG_PROMETHEUS_URL" not in os.environ
    # what was chosen can be changed: nothing else would ever ask again
    found.metrics, found.metrics_problem = "Mimir", ""
    monkeypatch.setattr(connect_cli, "pick", lambda question, options, default: "" if ("", "in the cluster") in options and default.name == "mimir-gateway"
                        else pytest.fail(str(options)))
    assert connect_cli.choose_metrics(kit.console(), found, True) == "metrics from the cluster, if it has any"
    assert "metrics" not in connect.saved() or connect.saved()["metrics"] == {}
    assert "SNIFFDOG_PROMETHEUS_HEADERS" not in os.environ


@pytest.mark.parametrize("pasted,address", [
    ("prometheus.example.com/graph", "https://prometheus.example.com"),
    ("https://prometheus-prod-13.grafana.net/api/prom/push", "https://prometheus-prod-13.grafana.net/api/prom"),
    (" https://p.example.com/api/v1/query ", "https://p.example.com"), ("localhost:9090/", "http://localhost:9090"), (GOOGLE + "/", GOOGLE)])
def test_what_people_paste_as_an_address(pasted, address):
    from sniffdog.connect import tidy_address

    assert tidy_address(pasted) == address
