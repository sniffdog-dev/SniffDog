"""The first hour on somebody else's machine and in somebody else's cluster: the real program, as a process of its own,
against a pretend cluster over HTTP (tests/pretend.py). What counts is what is on the screen."""

import json
import os
import subprocess
import sys
import threading

import pytest

from .pretend import Pretend
from .pretend_model import Provider


@pytest.fixture
def shop():
    """A small cluster: a healthy checkout, and payments, which keeps running out of memory."""
    with Pretend() as c:
        c.node()
        c.workload("shop", "checkout")
        c.workload("shop", "payments", dies="OOMKilled")
        yield c


def plain(ran):
    """What a person reads, in one line: boxes and line breaks depend on the width of the terminal."""
    return " ".join("".join(" " if ch in "│┌┐└┘─" else ch for ch in ran.text).split())


# ── answers of a real API server ──

def test_an_empty_field_does_not_hide_the_whole_cluster(shop):
    """A Service without endpoints has "endpoints": null, a node can have an image without a name, an old event no object. The
    client library refuses a whole list over one of them."""
    shop.workload("shop", "cart", replicas=1)
    shop.get("discovery.k8s.io/v1", "endpointslices", "cart-x1", "shop")["endpoints"] = None
    for pod in shop.objects[("v1", "pods")].values():
        pod["status"]["containerStatuses"][0].pop("imageID", None)
    shop.get("v1", "nodes", "node-1")["status"]["images"] = [{"names": None, "sizeBytes": 1}]
    shop.add("v1", "events", {"metadata": {"name": "e1", "namespace": "shop"}, "involvedObject": None, "reason": "Odd", "message": None})
    ran = shop.sniffdog("brief")
    assert ran.code == 0 and "shop/payments" in ran.text and "failed" not in ran.text


def test_looking_at_a_cluster_loads_no_language_model():
    """It cost every command most of a second."""
    code = ("import sys, backend.harness.executors, sniffdog.brief_cli, sniffdog.cluster, sniffdog.hello\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('langchain_core', 'langgraph', 'langsmith')))")
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert ran.stdout.strip() == "[]", ran.stdout + ran.stderr


def test_answers_are_read_as_they_were_sent(shop, monkeypatch):
    """Plain data, for lists and for logs: one line of JSON in a log is a line, not a dictionary."""
    from kubernetes import client

    from backend.harness import kube

    monkeypatch.setenv("KUBECONFIG", shop.kubeconfig)
    core = client.CoreV1Api(kube.api_client())
    pods = core.list_namespaced_pod("shop")
    assert pods["items"][0]["metadata"]["creationTimestamp"].endswith("Z")
    line = json.dumps({"level": "error", "ok": True})
    shop.logs["shop/payments-7c9d8f6b5-bbbbb"] = line
    assert core.read_namespaced_pod_log("payments-7c9d8f6b5-bbbbb", "shop") == line
    shop.logs["shop/payments-7c9d8f6b5-bbbbb"] = b"caf\xe9 closed\nsecond line\n"  # not UTF-8
    assert core.read_namespaced_pod_log("payments-7c9d8f6b5-bbbbb", "shop").splitlines() == ["caf\ufffd closed", "second line"]


# ── between a person and their cluster ──

def status(monkeypatch, kubeconfig):
    from backend.harness import kube

    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
    return kube.cluster_status()


@pytest.mark.parametrize("text, says", [
    (b"apiVersion: v1\nclusters: [oops\n", "is not valid YAML (line"),
    (b"", "is empty"),
    (b"just some words", "is not a kubeconfig"),
    (b"apiVersion: v1\nkind: Config\n", "lists no cluster"),
])
def test_a_kubeconfig_that_is_not_one_is_called_what_it_is(shop, monkeypatch, text, says):
    file = shop.folder / "config"
    file.write_bytes(text)
    s = status(monkeypatch, file)
    assert not s.ok and says in s.problem and str(file) in s.problem + s.fix or says == "lists no cluster" and says in s.problem
    assert "sniffdog connect" in s.fix


def test_a_context_that_is_missing_is_named_with_the_ones_there_are(shop, monkeypatch):
    two = [shop.context("staging"), shop.context("prod")]
    s = status(monkeypatch, shop.write_kubeconfig("gone", two, current="old"))
    assert "no context called old" in s.problem and "staging, prod" in s.fix
    s = status(monkeypatch, shop.write_kubeconfig("none", two, current=""))
    assert "no current context" in s.problem and "staging, prod" in s.fix


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_a_kubeconfig_is_read_however_windows_wrote_it(shop, monkeypatch, encoding):
    """PowerShell 5 writes UTF-16 with > and a byte order mark with Set-Content; names may have any letters."""
    file = shop.folder / "config"
    text = open(shop.write_kubeconfig("odd", [shop.context("Prod Zürich (日本)")]), encoding="utf-8").read()
    file.write_text(json.dumps(json.loads(text), ensure_ascii=False), encoding=encoding)
    s = status(monkeypatch, file)
    assert s.ok and s.context == "Prod Zürich (日本)"


LOGIN = {"apiVersion": "client.authentication.k8s.io/v1beta1", "kind": "ExecCredential", "status": {"token": "good"}}


def helper(shop, name, *lines):
    """A kubeconfig that logs in with a program of this name; ``lines`` is what the program does, None when it isn't installed."""
    if lines:
        shop.program(name, "import json, sys, time\n" + "\n".join(lines))
    user = {"exec": {"apiVersion": LOGIN["apiVersion"], "command": name, "args": ["get-token"], "env": None}}
    return shop.write_kubeconfig("login", [shop.context("prod", user=user)])


@pytest.fixture
def helpers(shop, monkeypatch):
    from backend.harness import login

    monkeypatch.setenv("PATH", shop.env()["PATH"])
    monkeypatch.setattr(login, "_KEPT", {})
    return shop


def test_a_login_helper_that_is_missing_is_named_with_the_way_to_get_it(helpers, monkeypatch):
    s = status(monkeypatch, helper(helpers, "gke-gcloud-auth-plugin"))
    assert "gke-gcloud-auth-plugin, which is not installed" in s.problem and "gcloud components install" in s.fix


def test_an_expired_login_says_what_the_helper_said_and_how_to_log_in(helpers, monkeypatch):
    said = "Error when retrieving token from sso: Token has expired and refresh failed"
    s = status(monkeypatch, helper(helpers, "aws", f"sys.stderr.write({said!r})", "sys.exit(255)"))
    assert said in s.problem and "`aws sso login`" in s.fix
    assert helpers.asked == [], "a cluster that would answer 'unauthorized' was asked without a login"


def test_a_login_helper_runs_once_for_many_connections(helpers, monkeypatch):
    from backend.harness import kube

    runs = helpers.folder / "runs"
    file = helper(helpers, "aws", f"open({str(runs)!r}, 'a').write('x')", f"print(json.dumps({LOGIN!r}))")
    assert status(monkeypatch, file).ok and kube.cluster_status().ok and runs.read_text() == "x"


def test_a_login_helper_nobody_answers_is_stopped(helpers, monkeypatch):
    from backend.harness import login

    monkeypatch.setattr(login, "PATIENCE_ALONE", 1.5)
    s = status(monkeypatch, helper(helpers, "kubelogin", "sys.stderr.write('Open https://example.test/device and enter ABC123\\n')",
                                   "sys.stderr.flush()", "time.sleep(60)"))
    assert "still waiting after" in s.problem and "ABC123" in s.problem and "`az login`" in s.fix


def test_what_a_login_helper_asks_is_seen_while_the_screen_is_being_redrawn(capsys):
    """Windows programs end their lines with \\r\\n, and rich drops what stands before a \\r."""
    from rich.console import Console

    from backend.harness import login

    con = Console(force_terminal=True, width=100)
    with con.status("looking"):
        login._show(b"Open the page and enter ABC123\r\n")
    assert "ABC123" in capsys.readouterr().out


def test_a_program_that_hangs_is_stopped_with_everything_it_started(shop):
    """aws, gcloud and az are command files on Windows: stopping only those left their child, and us, waiting."""
    import time

    from backend.harness import programs

    slow = shop.program("slow", f"import subprocess, sys\nsubprocess.run([{sys.executable!r}, '-c', 'import time; time.sleep(30)'])")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        programs.run([str(slow)], timeout=1.5)
    assert time.monotonic() - started < 10
    quick = shop.program("quick", "import sys\nprint('caf\\u00e9'.encode().decode('latin-1'))\nsys.exit(3)")
    assert programs.run([str(quick)], timeout=20).returncode == 3


def test_many_clusters_are_asked_at_once_and_only_for_a_moment(shop, monkeypatch):
    import time

    from sniffdog import connect

    shop.fault = lambda method, path: "hang"
    monkeypatch.setattr(connect, "LOOK_SECONDS", 2.0)
    monkeypatch.setattr(connect, "kubeconfig_files", lambda: [file])
    monkeypatch.setattr(connect, "ASKED_AT_ONCE", 8)
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
    file = shop.write_kubeconfig("many", [shop.context(f"team-{i:03}") for i in range(60)], current="team-041")
    monkeypatch.setenv("KUBECONFIG", file)
    started = time.monotonic()
    found = connect.find_clusters()
    assert time.monotonic() - started < 6 and len(found) == 60
    assert found[0].context == "team-041" and found[0].current and any(c.ok is None for c in found)


def test_a_long_list_of_clusters_stays_on_one_screen(monkeypatch):
    from rich.console import Console

    from sniffdog import connect, connect_cli
    from sniffdog.ui import THEME

    clusters = [connect.Cluster(context=f"team-{i:03}", file="x", ok=i % 50 == 0, problem="Can't reach the cluster.",
                                fix="Check your VPN.", current=i == 1) for i in range(200)]
    offered = []
    monkeypatch.setattr(connect_cli, "pick", lambda message, options, default=None: offered.extend(options))
    con = Console(record=True, width=100, theme=THEME)
    connect_cli.render(con, connect.Found(clusters=clusters))
    connect_cli.choose_cluster(con, connect.Found(clusters=clusters), True)
    assert len(con.export_text().splitlines()) < 40
    assert len(offered) <= 15 and offered[0][1].startswith("✓") and "by name" in offered[-2][1]


def test_a_cluster_that_never_answers_is_waited_for_once(shop, monkeypatch):
    shop.fault = lambda method, path: "hang"
    ran = shop.sniffdog("brief", SNIFFDOG_KUBE_TIMEOUT="2")
    assert ran.code == 1 and "Can't reach the cluster" in plain(ran) and "VPN" in plain(ran)
    assert len(shop.asked) == 1, shop.asked


def test_a_busy_cluster_is_asked_again_instead_of_given_up(shop):
    turn = iter(range(10 ** 6))
    busy = {"kind": "Status", "status": "Failure", "reason": "TooManyRequests", "code": 429, "message": "try again later"}
    shop.fault = lambda method, path: (429, busy, {"Retry-After": "0"}) if next(turn) % 3 == 0 else None
    ran = shop.sniffdog("brief")
    assert ran.code == 0 and "shop/payments" in ran.text and "429" not in ran.text


# ── an account that may not do everything ──

READ = ("get", "list", "watch")
CLUSTER_WIDE = ("nodes", "namespaces", "persistentvolumes", "storageclasses", "ingressclasses", "priorityclasses", "volumeattachments")


def in_shop(verb, group, resource, namespace):
    """What most people at a larger company have: the built-in role ``view`` in one namespace."""
    return namespace == "shop" and verb in READ and resource not in ("secrets", *CLUSTER_WIDE)


def looked(cluster, monkeypatch, may, namespace="shop"):
    """The brief as data for an account with these rights, whose context has this namespace; and it on the screen."""
    from rich.console import Console

    from sniffdog import brief_cli, kit
    from sniffdog.ui import THEME

    cluster.may = may
    kit.forget()
    monkeypatch.setenv("KUBECONFIG", cluster.write_kubeconfig("rights", [cluster.context("prod", namespace=namespace)]))
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
    b, _ = brief_cli.collect(kit._real_kube(), 86400, cluster=True)
    con = Console(record=True, width=200, theme=THEME, file=open(cluster.folder / "screen", "w", encoding="utf-8"))
    brief_cli.render(con, b, "prod", brief_cli.NOW(), everything=True)
    return b, con.export_text()


def test_the_one_namespace_an_account_may_read_is_checked(shop, monkeypatch):
    b, screen = looked(shop, monkeypatch, in_shop)
    assert any("shop/payments has no working replica" in f["title"] for f in b["cluster"]["findings"])
    assert "only shop was read" in screen and "your account may not read" in screen and "nodes" in screen
    from sniffdog import looks

    parts = looks.areas(b["cluster"])
    # the API server says to everybody whether it is ready; its nodes and DNS it shows to nobody without the right
    assert parts["nodes"] == parts["dns"] == "unknown" and parts["control_plane"] == parts["network"] == "partly"


def test_what_can_not_be_read_is_never_called_fine(monkeypatch):
    from sniffdog import looks

    with Pretend() as c:
        c.node()
        c.workload("shop", "checkout")
        b, screen = looked(c, monkeypatch, lambda verb, group, resource, ns: verb in READ and resource not in ("events", "nodes", "secrets"))
    assert not b["casualties"] and "not made: your account may not read" in screen
    assert "Nodes, " in screen and "nodes: no permission" in screen, "--all says what each part would need"
    assert "ok" not in {looks.areas(b["cluster"])[a] for a in ("nodes", "scheduling")}
    assert "no permission to read events" in screen


def test_without_any_right_it_says_so_instead_of_nothing_is_wrong(shop):
    shop.may = lambda *a: False
    ran = shop.sniffdog("brief")
    said = plain(ran)
    assert ran.code == 1 and "may not list the namespaces of pretend, and may not read pods in default" in said
    assert "kubectl config set-context pretend --namespace=<namespace>" in said and "Nothing" not in said
    said = plain(shop.sniffdog("brief", "-n", "shop"))
    assert "may not read pods in shop" in said and "`view`" in said


def test_an_account_with_each_namespace_on_its_own_sees_them_all(monkeypatch):
    with Pretend() as c:
        for ns in ("a", "b", "c", "d", "e"):
            c.workload(ns, "web", dies="OOMKilled" if ns == "d" else "")
        b, screen = looked(c, monkeypatch, lambda verb, group, resource, ns: resource == "namespaces" or (
            verb in READ and ns in ("a", "b", "c", "d")))
    assert [x["ref"] for x in b["casualties"]] == ["d/web"] and b["totals"]["workloads"] == 4
    assert "no permission to read pods in default, e" in screen


def test_a_failure_is_not_taken_for_a_missing_right(monkeypatch):
    """Every namespace is read on its own, and the network goes: that was reported as "no permission"."""
    with Pretend() as c:
        for ns in ("a", "b", "c", "d"):
            c.workload(ns, "web")
        c.fault = lambda method, path: "cut" if path.startswith("/api/v1/namespaces/b/pods") else None
        with pytest.raises(Exception) as failed:
            looked(c, monkeypatch, lambda verb, group, resource, ns: resource == "namespaces" or ns != "")
    assert "permission" not in str(failed.value)


def test_doctor_asks_about_the_namespace_an_account_has(shop, monkeypatch):
    from sniffdog import doctor

    from backend.harness import kube

    shop.may = lambda verb, group, resource, ns: in_shop(verb, group, resource, ns) or (ns == "shop" and resource in ("deployments", "jobs"))
    monkeypatch.setenv("KUBECONFIG", shop.write_kubeconfig("rights", [shop.context("prod", namespace="shop")]))
    said = doctor.check_access(kube.api_client())
    assert said.ok and "in shop" in said.detail
    shop.may = in_shop
    said = doctor.check_access(kube.api_client())
    assert said.ok is None and "can investigate in shop" in said.detail
    shop.may = lambda *a: False
    said = doctor.check_access(kube.api_client())
    assert said.ok is False and "nor in shop" in said.detail


# ── the model ──

NO_CREDIT = {
    "ANTHROPIC_API_KEY": (400, {"type": "error", "error": {"type": "invalid_request_error", "message":
                                "Your credit balance is too low to access the Anthropic API."}}),
    "OPENAI_API_KEY": (429, {"error": {"message": "You exceeded your current quota, please check your plan and billing details.",
                                       "type": "insufficient_quota", "code": "insufficient_quota"}}),
}


def test_the_first_question_through_a_company_proxy(shop):
    """The proxy signs every answer with the company's own certificate; the cluster on this machine is not asked through it."""
    with Provider([[("k8s_get", {"kind": "pods", "namespace": "shop"})], "payments runs out of memory."]) as model:
        env = {**model.behind_a_proxy(), "NO_PROXY": None}
        ran = shop.sniffdog("ask", "why is payments down?", ANTHROPIC_API_KEY="sk-ant-pretend", timeout=120, **env)
    assert ran.code == 0 and "payments runs out of memory." in ran.text and "kubectl get pods -n shop" in ran.text
    assert {host for host, _, _ in model.asked} == {"api.anthropic.com"}
    assert any(path.startswith("/api/v1/namespaces/shop/pods") for _, path in shop.asked)


@pytest.mark.parametrize("code, body, means", [
    (401, {"error": {"message": "invalid x-api-key"}}, "invalid_key"),
    (400, [{"error": {"code": 400, "message": "API key not valid. Please pass a valid API key."}}], "invalid_key"),
    (400, NO_CREDIT["ANTHROPIC_API_KEY"][1], "no_credit"),
    (429, NO_CREDIT["OPENAI_API_KEY"][1], "no_credit"),
    (429, {"error": {"message": "Rate limit reached for gpt-5.4-mini", "code": "rate_limit_exceeded"}}, "rate_limited"),
    (404, {"error": {"message": "The model `gpt-9` does not exist", "code": "model_not_found"}}, "no_model"),
    (400, {"error": {"message": "registry.ollama.ai/library/gemma:2b does not support tools"}}, "no_tools"),
    (400, {"error": {"message": "the prompt is longer than the context length currently available to the model; shorten the prompt, adjust the "
                                "context length in settings, or use a model with a longer context length"}}, "too_long"),  # Ollama
    (400, {"error": {"code": 400, "message": "the request exceeds the available context size. try increasing the context size or enable context "
                                             "shift", "type": "exceed_context_size_error"}}, "too_long"),  # llama.cpp
    (400, {"error": {"message": "This model's maximum context length is 4096 tokens. However, you requested 9120 tokens"}}, "too_long"),  # vLLM
    (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "prompt is too long: 210000 tokens > 200000 maximum"}}, "too_long"),
    (400, {"error": {"message": "messages: field required"}}, "error"),
    (529, {"error": {"message": "Overloaded"}}, "outage"),
])
def test_what_a_provider_means_by_its_refusal(code, body, means):
    from sniffdog.llm import _status_of

    assert _status_of(code, json.dumps(body)) == means


@pytest.fixture
def new_connections():
    """The providers' libraries keep a connection for the next model: one from an earlier test would go past the pretend provider."""
    import importlib

    def let_go() -> None:
        for name in ("langchain_anthropic._client_utils", "langchain_openai.chat_models._client_utils"):
            for kept in vars(importlib.import_module(name)).values():
                getattr(kept, "cache_clear", lambda: None)()

    let_go()
    yield
    let_go()


@pytest.mark.parametrize("env", list(NO_CREDIT))
def test_no_credit_is_not_called_rate_limited(env, monkeypatch, new_connections):
    """Whoever is told to wait a moment waits for nothing: an account without credit never answers."""
    from sniffdog import llm

    with Provider(lambda *request: NO_CREDIT[env]) as model:
        for k, v in {env: "pretend", **model.behind_a_proxy()}.items():
            monkeypatch.setenv(k, v)
        chat = llm.build_model({"ANTHROPIC_API_KEY": "anthropic:claude-haiku-5-5", "OPENAI_API_KEY": "openai:gpt-5.4-mini"}[env])
        chat.max_retries = 0
        with pytest.raises(Exception) as refused:
            chat.invoke("hello")
        said = llm.explain_failure(refused.value)
        assert "no credit" in said and "Error code" not in said and "{" not in said and said.startswith(("Anthropic", "OpenAI"))
        assert llm.provider_failure(refused.value) == ("no credit", True)
        key = llm.check_key(env.split("_")[0].lower(), "pretend")
        assert key.status == "no_credit" and "no credit" in key.advice


def test_a_certificate_nobody_told_python_about_is_named(monkeypatch):
    from sniffdog import llm

    with Provider() as model:
        for k, v in {"GROQ_API_KEY": "pretend", **model.behind_a_proxy(trusted=False)}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        chat = llm.build_model("groq:openai/gpt-oss-120b")  # langchain keeps its connections to each provider
        chat.max_retries = 0
        with pytest.raises(Exception) as refused:
            chat.invoke("hello")
        assert "SSL_CERT_FILE" in llm.explain_failure(refused.value)
        assert llm.check_key("groq", "pretend").status == "certificate"


def test_a_model_on_this_machine_that_is_gone_says_how_to_start_it():
    from langchain_openai import ChatOpenAI

    from sniffdog import llm

    with Provider() as model:
        url = f"{model.url}/v1"
    with pytest.raises(Exception) as refused:
        ChatOpenAI(model="x", api_key="local", base_url=url, max_retries=0).invoke("hello")
    assert "ollama serve" in llm.explain_failure(refused.value)


def test_a_locked_keychain_is_no_dead_end(tmp_path):
    from sniffdog.llm import KeyStore

    class Locked:
        def set_password(self, *a):
            raise RuntimeError("the keychain is locked")

        get_password = delete_password = set_password

    store = KeyStore(home=tmp_path, keyring=Locked())
    store.set("groq", "gsk_x")
    assert store.get("groq") == "gsk_x" and store.where("groq").startswith("file")


@pytest.mark.parametrize("host, port, no_proxy, outside", [
    ("127.0.0.1", 6443, "", True), ("localhost", 6443, "", True), ("::1", 6443, "", True),
    ("10.1.2.3", 443, "10.0.0.0/8", True), ("11.1.2.3", 443, "10.0.0.0/8", False),
    ("k8s.corp.example", 443, ".corp.example", True), ("k8s.corp.example", 443, "corp.example", True),
    ("notcorp.example", 443, "corp.example", False), ("k8s.example", 443, "*", True),
    ("k8s.example", 6443, "k8s.example:6443", True), ("k8s.example", 443, "k8s.example:6443", False),
    ("k8s.example", 443, "", False),
])
def test_no_proxy_is_read_as_kubectl_reads_it(host, port, no_proxy, outside):
    from backend.harness.kube import outside_the_proxy

    assert outside_the_proxy(host, port, no_proxy) is outside


def test_the_cluster_is_reached_through_the_proxy_kubectl_would_take(shop, monkeypatch):
    from backend.harness import kube

    for k in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "SNIFFDOG_KUBE_CONTEXT"):
        monkeypatch.delenv(k, raising=False)
    far = shop.context("far", server="https://k8s.corp.example")
    monkeypatch.setenv("KUBECONFIG", shop.write_kubeconfig("far", [far]))
    assert kube.api_client().configuration.proxy is None
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:3128")
    assert kube.api_client().configuration.proxy == "http://proxy.corp.example:3128"
    monkeypatch.setenv("NO_PROXY", ".corp.example")
    assert kube.api_client().configuration.proxy is None
    far["cluster"]["proxy-url"] = "http://bastion:8080"
    monkeypatch.setenv("KUBECONFIG", shop.write_kubeconfig("bastion", [far]))
    assert kube.api_client().configuration.proxy == "http://bastion:8080"


# ── metrics out of reach, and rights a test needs ──

def view_only(verb, group, resource, namespace):
    """Kubernetes' built-in role ``view``, everywhere."""
    return verb in READ and resource not in ("secrets", "services/proxy", *CLUSTER_WIDE[:1], *CLUSTER_WIDE[2:])


@pytest.fixture
def connected(shop, monkeypatch):
    """This process connected to the shop's cluster."""
    from backend.harness import prometheus

    monkeypatch.setenv("KUBECONFIG", shop.write_kubeconfig("here", [shop.context("prod", namespace="shop")]))
    for k in ("SNIFFDOG_KUBE_CONTEXT", "SNIFFDOG_PROMETHEUS_URL", "SNIFFDOG_PROMETHEUS_HEADERS", "SNIFFDOG_HARNESS_EXECUTOR"):
        monkeypatch.delenv(k, raising=False)
    prometheus.forget_prometheus()
    yield shop
    prometheus.forget_prometheus()


KUBE_503 = (503, {"kind": "Status", "status": "Failure", "code": 503, "message": 'no endpoints available for service "prometheus"'})


@pytest.mark.parametrize("answer, may, says, to_do", [
    (None, view_only, "lacks the right to get services/proxy in monitoring", "SNIFFDOG_PROMETHEUS_URL"),
    ((401, {"error": "unauthorized"}), None, "asks for a login", "SNIFFDOG_PROMETHEUS_TOKEN"),
    ((302, b"", {"Location": "https://sso.example/login"}), None, "asks for a login", "SNIFFDOG_PROMETHEUS_TOKEN"),
    ((200, b"<html>Sign in</html>"), None, "asks for a login", "SNIFFDOG_PROMETHEUS_TOKEN"),
    ((401, b"no org id"), None, "several tenants", "X-Scope-OrgID"),
    (KUBE_503, None, "no running pod", "kubectl -n monitoring get pods"),
    ((404, b"404 page not found"), None, "does not answer like a Prometheus", "SNIFFDOG_PROMETHEUS_URL"),
])
def test_a_prometheus_out_of_reach_is_not_called_missing(connected, answer, may, says, to_do):
    """All of these were "No Prometheus found, install one"."""
    from backend.harness import kube
    from sniffdog import doctor

    connected.with_prometheus(lambda path, params: answer)
    connected.may = may or connected.may
    said = doctor.check_metrics(kube.api_client())
    assert said.ok is False and says in said.detail and to_do in said.fix and "Install" not in said.fix


def test_not_being_allowed_to_look_is_not_called_missing_either(connected):
    from backend.harness import kube
    from sniffdog import doctor

    connected.may = in_shop
    said = doctor.check_metrics(kube.api_client())
    assert "could not look for a Prometheus" in said.detail and "SNIFFDOG_PROMETHEUS_URL" in said.fix


def test_a_tenant_header_reaches_a_prometheus_in_the_cluster(connected, monkeypatch):
    from backend.harness import kube, prometheus

    connected.with_prometheus(lambda path, params: None if connected.prom_headers.get("X-Scope-Orgid", connected.prom_headers.get(
        "X-Scope-OrgID")) == "team-a" else (401, b"no org id"))
    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_HEADERS", "X-Scope-OrgID=team-a")
    assert prometheus.find_prometheus(kube.api_client()) is None and "tenants" in prometheus.why_none()[0]
    assert "sniffdog connect" in prometheus.why_none()[1]  # one that was only found gets no header, whoever set it
    prometheus.forget_prometheus()
    prometheus.remember(prometheus.PromService("monitoring", "prometheus", 9090), by="person")
    assert prometheus.find_prometheus(kube.api_client()).service.name == "prometheus"


def test_a_password_in_the_address_of_prometheus_is_used_and_never_shown(monkeypatch):
    import base64

    from backend.harness import prometheus, stores

    monkeypatch.setenv("SNIFFDOG_PROMETHEUS_URL", "https://12345:glc_secret@prom.example/api/prom")
    found = prometheus.find_prometheus()
    assert found.label == "https://prom.example/api/prom"
    with found.client() as http:
        sent = http.build_request("GET", "/api/v1/query")
        stores.log_in(sent)
        assert str(sent.url) == "https://prom.example/api/prom/api/v1/query"  # what is logged of a request, by whomever
        assert sent.headers["authorization"] == "Basic " + base64.b64encode(b"12345:glc_secret").decode()


FIX_PAYMENTS = {"workload": {"namespace": "shop", "deployment": "payments"},
                "change": [{"container": "app", "resources": {"limits": {"memory": "512Mi"}}}],
                "claim": {"metric": "health", "direction": "up", "min_effect_pct": 50}}


def test_whoever_may_not_test_hears_it_first_and_the_fix_waits(connected):
    """It ran into the missing right, ended as "couldn't tell", and the proposal was used up."""
    from sniffdog.backends import CLIError, LocalBackend

    connected.may = lambda verb, group, resource, ns: view_only(verb, group, resource, ns) or resource.startswith("deployments")
    backend = LocalBackend()
    backend.ensure_agent("claude")
    sub = backend.referee_submit(FIX_PAYMENTS, "claude")
    assert "create and delete on jobs" in sub["missing_rights"] and "deployments" not in sub["missing_rights"]
    connected.asked.clear()
    with pytest.raises(CLIError) as no:
        backend.referee_approve(sub["submission_id"])
    assert "in shop your account lacks create and delete on jobs" in str(no.value) and "Nothing was started" in str(no.value)
    assert not [a for a in connected.asked if a[0] != "GET" and "selfsubject" not in a[1]], "it had begun"
    assert backend.referee_view(sub["submission_id"])["outcome"] == "awaiting_approval"


def test_doctor_only_ticks_what_a_test_and_an_undo_can_do(connected):
    from backend.harness import kube
    from sniffdog import doctor

    lacking = {("patch", "deployments"), ("delete", "jobs"), ("create", "configmaps")}
    connected.may = lambda verb, group, resource, ns: (verb, resource) not in lacking
    said = doctor.check_access(kube.api_client())
    assert said.ok is None and "patch on deployments; delete on jobs" in said.detail and "permissions" in said.fix
    assert doctor.check_undo_timer(kube.api_client()).ok  # what goes back is held in a Secret, or in a ConfigMap: one of them does
    lacking |= {("create", "secrets"), ("delete", "cronjobs")}
    said = doctor.check_undo_timer(kube.api_client())
    assert said.ok is None and "delete on cronjobs; create on secrets or configmaps" in said.detail
    connected.may = lambda *a: True
    assert doctor.check_access(kube.api_client()).ok and doctor.check_undo_timer(kube.api_client()).ok


def test_a_key_found_in_the_environment_is_named_before_it_is_used(shop):
    """Somebody set it for another program: Sniffdog may use it, and says so."""
    said = "key from ANTHROPIC_API_KEY in your environment"
    with Provider(["It ran out of memory."]) as model:
        env = {"ANTHROPIC_API_KEY": "sk-ant-pretend", **model.behind_a_proxy()}
        asked = plain(shop.sniffdog("ask", "why?", timeout=120, **env))
        assert f"anthropic:claude-haiku-5-5 · {said}" in asked and asked.index(said) < asked.index("It ran out of memory.")
        assert said in plain(shop.sniffdog("doctor", timeout=120, **env))
        assert said in plain(shop.sniffdog("connect", "--yes", "--no-cloud", timeout=120, **env))


def test_a_key_given_to_sniffdog_needs_no_word(monkeypatch):
    from sniffdog import llm

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert llm.borrowed("groq:openai/gpt-oss-120b") == "" == llm.borrowed("local:bloodhound1")


# ── a Prometheus that knows little, and clocks that differ ──

def vector(*rows, at=None):
    import time

    return {"resultType": "vector", "result": [{"metric": labels, "value": [time.time() if at is None else at, str(v)]}
                                               for v, labels in rows]}


def only(**answers):
    """A Prometheus that answers "vector(1)" and queries with one of these words in them; ``answers``: word -> data."""
    def answer(path, params):
        q = params.get("query", "")
        return vector((1, {})) if q == "vector(1)" else next((a for word, a in answers.items() if word in q), None)
    return answer


@pytest.mark.parametrize("answer, ok, says", [
    (only(), None, "it has no container metrics"),
    (lambda path, params: None if any(w in params["query"] for w in ("pod!=", "node", "(up)")) else vector((4, {})), None,
     "don't say which pod they are from"),
    (lambda path, params: vector((1, {})) if params["query"] == "vector(1)" else (
        422, {"status": "error", "errorType": "execution", "error": "would load too many samples"}), False, "refuses what Sniffdog asks: would load"),
])
def test_doctor_tells_what_a_prometheus_lacks(connected, answer, ok, says):
    from backend.harness import kube
    from sniffdog import doctor

    connected.with_prometheus(answer)
    said = doctor.check_metrics(kube.api_client())
    assert said.ok is ok and says in said.detail and said.fix


def test_a_prometheus_without_data_is_not_a_missing_prometheus(connected, monkeypatch):
    from sniffdog.checkup import without_metrics

    connected.with_prometheus(only())
    b, _ = looked(connected, monkeypatch, lambda *a: True)
    said = without_metrics(b["cluster"]["not_checked"])
    assert "no data in your Prometheus" in said and "need Prometheus" not in said


@pytest.mark.parametrize("ahead", [-900.0, 900.0])
def test_readings_are_not_old_because_two_clocks_differ(connected, ahead):
    """This machine a quarter of an hour ahead of the cluster took every reading for an old one: "no data for this workload"."""
    import asyncio
    import time

    from backend.harness import kube, prometheus

    connected.ahead = ahead
    connected.with_prometheus(lambda path, params: vector((1, {}), at=time.time() + ahead) if params["query"] == "vector(1)" else
                              vector((0.5, {"pod": "payments-7c9d8f6b5-bbbbb"}), at=time.time() + ahead))
    source = prometheus.find_prometheus(kube.api_client()).source()
    entity = prometheus.k8s_entity_id("shop", "payments")
    assert asyncio.run(source.read(entity, "error_rate")) == 0.5
    assert asyncio.run(source.read_pods(entity, "memory_usage")) == {"payments-7c9d8f6b5-bbbbb": 0.5}


def test_an_old_reading_is_still_an_old_reading(connected):
    import asyncio
    import time

    from backend.harness import kube, prometheus

    connected.with_prometheus(lambda path, params: vector((1, {}), at=time.time() - (0 if params["query"] == "vector(1)" else 900)))
    source = prometheus.find_prometheus(kube.api_client()).source()
    assert asyncio.run(source.read(prometheus.k8s_entity_id("shop", "payments"), "error_rate")) is None


@pytest.mark.parametrize("ahead", [0.0, 1200.0, -1200.0])
def test_the_undo_timer_goes_by_the_clusters_clock(connected, ahead):
    """Twenty minutes ahead of this machine, the cluster would have found the minute already gone, and waited a year."""
    import time

    from backend.harness import kube, undo

    connected.ahead = ahead
    deadline = time.time() + 600
    assert abs(undo.in_cluster_time(kube.api_client(), deadline) - (deadline + ahead)) < 3


# ── size ──

def test_everything_is_read_once_and_compressed(shop):
    """The brief and the cluster checks each read every pod and ReplicaSet of the cluster, uncompressed: 64 MB for 5,000 pods."""
    shop.workload("shop", "wide", replicas=250)
    ran = shop.sniffdog("brief")
    assert ran.code == 0 and "shop/payments" in ran.text
    read = [path.split("?")[0] for method, path in shop.asked if method == "GET"]
    for kind in ("/api/v1/pods", "/api/v1/events", "/apis/apps/v1/replicasets", "/apis/apps/v1/deployments"):
        assert read.count(kind) == 1, f"{kind}: {read.count(kind)} times"
    pods = len(json.dumps(list(shop.objects[("v1", "pods")].values())))
    assert pods > 200_000 and shop.sent < pods, "the lists were not compressed"


def test_logs_and_lists_survive_compression(connected):
    from kubernetes import client

    from backend.harness import kube

    line = "word " * 60_000
    connected.logs["shop/payments-7c9d8f6b5-bbbbb"] = line
    core = client.CoreV1Api(kube.api_client())
    assert core.read_namespaced_pod_log("payments-7c9d8f6b5-bbbbb", "shop") == line
    assert kube.request(kube.api_client(), "GET", "/api/v1/namespaces/shop/pods/payments-7c9d8f6b5-bbbbb/log")[1].decode() == line


# ── nothing is decided on what was read a while ago ──

def test_a_fix_is_decided_on_what_is_there_at_that_moment(connected):
    """A look reads everything once. Whoever writes afterwards reads for themselves."""
    from backend.harness.referee import RefereeStore
    from sniffdog import brief_cli, kit
    from sniffdog.backends import LocalBackend

    kit.forget()
    brief_cli.collect(kit._real_kube(), 86400, cluster=True)
    limits = connected.get("apps/v1", "deployments", "payments", "shop")["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
    limits["memory"] = "300Mi"  # somebody changes it after the look
    backend = LocalBackend()
    backend.ensure_agent("claude")
    connected.asked.clear()
    sub = backend.referee_submit(FIX_PAYMENTS, "claude")
    assert sub["status"] == "awaiting_approval" and RefereeStore(backend.memory).get(sub["submission_id"])
    assert ("GET", "/apis/apps/v1/namespaces/shop/deployments/payments") in connected.asked
    from sniffdog.cluster import ClusterReader

    limits["memory"] = "310Mi"  # and once more while the approval is on the screen
    assert ClusterReader().settings_now("shop", "payments", "app")("limit", "memory") == "310Mi"


def test_after_logging_in_again_the_refused_login_is_not_used_again(helpers, monkeypatch):
    """The cluster refuses the login; the person logs in to the right account and presses Enter."""
    from backend.harness import kube
    from sniffdog import kit

    account = helpers.folder / "account"
    account.write_text("wrong")
    file = helper(helpers, "aws", f"t = open({str(account)!r}).read()", "print(json.dumps({**" + repr(LOGIN) + ", 'status': {'token': t}}))")
    helpers.fault = lambda method, path: (401, {"kind": "Status", "code": 401, "message": "Unauthorized"}) if account.read_text() == "wrong" else None
    assert "rejected your credentials" in status(monkeypatch, file).problem
    account.write_text("right")
    kit.forget()
    assert kube.cluster_status().ok and helpers.login == "Bearer right"


def test_a_cluster_that_answers_again_is_not_called_down(connected):
    """The first look failed; ten seconds later the VPN is on. What comes next in this process went by the old failure."""
    from backend.harness import kube
    from backend.harness.local import _kubernetes_executor

    kube.note_down(ConnectionError("refused"), "prod")
    assert kube.recently_down("prod") and _kubernetes_executor()[0] is None
    kube.note_up()
    assert _kubernetes_executor()[0] is not None


def test_a_kubeconfig_is_read_again_when_it_changes(shop, monkeypatch):
    from backend.harness import kube

    two = [shop.context("one"), shop.context("two")]
    file = shop.write_kubeconfig("live", two, current="one")
    monkeypatch.setenv("KUBECONFIG", file)
    monkeypatch.delenv("SNIFFDOG_KUBE_CONTEXT", raising=False)
    assert kube.current_context() == "one"
    kube.api_client()  # the library may write into what it was given: not into what is kept
    shop.write_kubeconfig("live", two, current="two")
    assert kube.current_context() == "two"
    for name in ("one", "two") * 20:  # as fast as it goes: within one tick of the clock, and always the same length
        shop.write_kubeconfig("live", two, current=name)
        assert kube.current_context() == name


# ── terminals ──

def test_without_a_terminal_it_looks_and_ends(shop):
    """In a pipe, a file or a CI job plain `sniffdog` said "no model configured" and nothing about the cluster."""
    ran = shop.sniffdog()
    assert ran.code == 0 and "shop/payments has no working replica" in plain(ran) and "model" not in ran.text.lower()
    assert "sniffdog brief has the details" in plain(ran)
    ran = shop.sniffdog(KUBECONFIG=None)
    assert ran.code == 1 and "No kubeconfig found" in plain(ran) and "Traceback" not in ran.text


@pytest.mark.parametrize("env", [{"PYTHONIOENCODING": "ascii"}, {"PYTHONIOENCODING": "cp1252"}, {"LC_ALL": "C", "PYTHONUTF8": "0"},
                                 {"NO_COLOR": "1", "TERM": "dumb"}])
def test_other_encodings_and_no_colour(shop, env):
    ran = shop.sniffdog("brief", **env)
    assert ran.code == 0 and "● Deployment shop/payments" in ran.out and "\x1b" not in ran.out and "Error" not in ran.err


def test_a_reader_that_goes_away_is_no_failure(shop):
    """`sniffdog brief | head -1`"""
    p = shop.start("brief", "--all")
    p.stdin.close()
    p.stdout.readline()
    p.stdout.close()
    assert p.stderr.read().decode() == "" and p.wait(60) in (0, 1)


def test_a_command_to_copy_is_never_cut_short():
    from rich.console import Console

    from sniffdog import looks

    name = "a-service-with-quite-a-long-name-indeed-7c9d8f6b5-x2x4z"
    con = Console(record=True, width=60)
    looks.card(con, {"severity": "broken", "title": "It is down", "why": "", "also": [], "next": "Read its log.",
                     "command": f"kubectl -n shop logs {name} --previous"})
    shown = "".join(ln.strip(" │") for ln in con.export_text().splitlines())
    assert name in shown and "…" not in shown


# ── interruptions, and a machine that is full or closed ──

@pytest.mark.parametrize("exc, says", [
    (OSError(28, "No space left on device"), "The disk is full"),
    (__import__("sqlite3").OperationalError("database or disk is full"), "The disk is full"),
    (__import__("sqlite3").OperationalError("database is locked"), "Another Sniffdog is writing"),
    (__import__("sqlite3").OperationalError("unable to open database file"), "SNIFFDOG_HOME"),
    (__import__("sqlite3").DatabaseError("file is not a database"), "is damaged"),
    (PermissionError(13, "Permission denied", "/home/me/.sniffdog/seen.json"), "can't write to /home/me/.sniffdog/seen.json"),
])
def test_a_full_or_closed_disk_is_said_in_plain_words(exc, says):
    from sniffdog import llm, unexpected

    assert says in unexpected.explain(exc) and says in llm.explain_failure(exc)


def test_what_nobody_expected_is_two_lines_and_a_file(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from sniffdog import backends, kit, unexpected
    from sniffdog.ui import THEME

    out = io.StringIO()
    monkeypatch.setattr(kit, "console", lambda: Console(file=out, width=200, theme=THEME))
    monkeypatch.setattr(backends, "HOME", tmp_path)
    try:
        {}["password=hunter2hunter2"]
    except KeyError as exc:
        assert unexpected.say(exc) == 1
    said = out.getvalue()
    assert "did not expect: KeyError" in said and "Traceback" not in said and "issues" in said and len(said.splitlines()) == 3
    kept = (tmp_path / "last-error.txt").read_text(encoding="utf-8")
    assert "Traceback" in kept and "hunter2" not in kept


def test_a_home_that_can_not_be_written_costs_the_records_and_not_the_look(shop):
    file = shop.folder / "a-file"
    file.write_text("x")
    ran = shop.sniffdog("brief", SNIFFDOG_HOME=str(file))
    assert ran.code == 0 and "shop/payments" in ran.text
    said = plain(shop.sniffdog("fixes", SNIFFDOG_HOME=str(file)))
    assert "can't write to" in said and "SNIFFDOG_HOME" in said and "cluster" not in said


def test_leaving_stops_a_test_and_waits_until_its_copies_are_gone(connected):
    """A second ctrl-c left the copies in the cluster and wrote down that they were removed."""

    import time

    from sniffdog import backends

    backend = backends.LocalBackend()
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"]
    deployments = connected.objects[("apps/v1", "deployments")]
    ended = []

    def approve():
        try:
            backend.referee_approve(sid)
        except BaseException as exc:  # noqa: BLE001
            ended.append(type(exc).__name__)

    test = threading.Thread(target=approve)
    test.start()
    until = time.monotonic() + 30
    while len(deployments) < 4 and time.monotonic() < until:
        time.sleep(0.05)
    assert len(deployments) == 4 and backends.tests_running()
    assert backends.stop_tests() and not backends.tests_running()
    test.join(10)
    assert sorted(n for _, n in deployments) == ["checkout", "payments"] and not connected.objects.get(("batch/v1", "jobs"))
    assert ended == ["CancelledError"] and backends.LocalBackend().referee_view(sid)["outcome"] == "inconclusive"


# ── the tests themselves ──

def test_no_test_can_reach_the_cluster_of_this_machine():
    """Plain `sniffdog` looks at the cluster now: an older test that calls it would have used the developer's own kubeconfig."""
    from kubernetes import config

    from backend.harness import kube

    assert not os.path.exists(os.environ["KUBECONFIG"]) and kube.current_context() in (None, "")
    with pytest.raises(config.ConfigException):
        kube.api_client()


# ── recording live ──

@pytest.mark.parametrize("gateway", [False, True])
def test_a_death_is_recorded_live(shop, gateway):
    """The client asks for compressed answers. A live stream is read as it comes: compressed by a gateway, every event was lost."""
    import time

    shop.compress_streams = gateway
    p = shop.start("brief", "--live")
    until = time.monotonic() + 40
    while {w[0] for w in shop.watching} != {"pods", "events"} and time.monotonic() < until:
        time.sleep(0.1)
    pod = next(o for (ns, name), o in shop.objects[("v1", "pods")].items() if name.startswith("checkout"))
    state = pod["status"]["containerStatuses"][0]
    state["restartCount"] = state.get("restartCount", 0) + 1
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["lastState"] = {"terminated": {"exitCode": 137, "reason": "OOMKilled", "startedAt": now, "finishedAt": now}}
    pod["metadata"]["resourceVersion"] = "999999"
    shop.happens("MODIFIED", "pods", pod)
    lines, reader = [], threading.Thread(target=lambda: lines.extend(iter(p.stdout.readline, b"")), daemon=True)
    reader.start()
    while time.monotonic() < until and not any(b"checkout" in ln and b"OOMKilled" in ln for ln in lines):
        time.sleep(0.1)
    p.kill()
    said = b"".join(lines).decode("utf-8", "replace")
    assert "checkout" in said and "OOMKilled" in said, said[-900:]


# ── leaving a question open ──

def test_leaving_the_approval_open_is_no_decision(connected):
    """Ctrl-C at the approval was remembered as "declined by a person", and the same wish answered with "tried here and failed"."""
    import asyncio

    from sniffdog import backends, lessons
    from sniffdog.agent import _failed_before
    from sniffdog.ui import ChatUI, make_console

    console = make_console(record=True, width=100, force_terminal=False, color_system=None)
    ui = ChatUI(console, thread="s-test", handle="alice", mode="local", model="anthropic:test")

    async def leaves(_prompt):
        raise KeyboardInterrupt

    decision = asyncio.run(ui.approve({"name": "test_change", "description": "Run it"}, leaves))
    assert decision == {"type": "reject", "message": lessons.LEFT_OPEN} and "nothing was started" in console.export_text()

    backend = backends.LocalBackend()
    backend.ensure_agent("claude")
    asked = ("shop", "payments", FIX_PAYMENTS["change"])
    backend.referee_reject(backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"], decision["message"])
    assert _failed_before(*asked) is None
    # a no is a no, and is remembered as one
    backend.referee_reject(backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"], "not approved")
    assert "declined by a person" in _failed_before(*asked)


def test_a_fix_that_only_waits_is_not_called_a_running_test(connected):
    from sniffdog import backends

    backend = backends.LocalBackend()
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"]
    with pytest.raises(backends.Waiting) as refused:
        backend.referee_submit(FIX_PAYMENTS, "claude")
    said = refused.value.sentence
    assert "already waits for a decision" in said and "being tested" not in said
    assert f"sniffdog referee approve {sid}" in said and f"sniffdog referee reject {sid}" in said
    assert f"already being tested on this workload (submission {sid})" in str(refused.value)  # the MCP server goes by these words


def test_a_fix_that_waits_is_brought_up_again_in_the_chat(shop):
    """The account lacked a right, so the fix waited. The same wish again ended in "another fix is already being tested"."""
    from .pretend_model import Provider

    seen = []

    def proposes_twice(host, path, body):
        done = [m for m in body.get("messages", []) if m.get("role") == "tool"]
        seen[:] = [str(m.get("content")) for m in done]
        if len(done) < 2:
            return [("propose_change", {"namespace": "shop", "deployment": "payments", "metric": "health", "direction": "up",
                                        "min_effect_pct": 50, "why": "it runs out of memory", "container": "app", "memory_limit": "512Mi"})]
        return "One fix waits for you."

    shop.may = lambda verb, group, resource, ns: verb in ("get", "list", "watch")
    with Provider(proposes_twice) as model:
        ran = shop.sniffdog("ask", "fix payments", timeout=90, **model.local())
    assert ran.code == 0 and len(seen) == 2, ran.text[-600:]
    first, again = (json.JSONDecoder().raw_decode(said)[0] for said in seen)  # a note may follow the answer
    assert first["status"] == "awaiting_approval" and first["missing_rights"]
    assert again["waiting"] == first["submission_id"] and "already waits for the person" in again["next"]


# ── rights, for every kind of workload ──

def test_the_rights_asked_for_are_those_of_the_workloads_own_kind():
    from backend.harness import rights

    patch = {"kind": "patch_container", "namespace": "shop"}
    assert rights.for_change([{**patch, "target": "statefulset/db"}], False) == [("patch", "statefulsets", "apps")]
    assert rights.for_change([{**patch, "target": "daemonset/agent"}], False) == [("patch", "daemonsets", "apps")]
    assert rights.for_change([{**patch, "target": "checkout"}], False) == [("patch", "deployments", "apps")]
    assert rights.for_change([{**patch, "kind": "scale_deployment", "target": "statefulset/db"}], False) == [("patch", "statefulsets/scale", "apps")]
    assert rights.for_change([{**patch, "kind": "patch_service", "target": "checkout"}], False) == [("patch", "services", "")]
    assert ("create", "deployments", "apps") in rights.for_change([{**patch, "target": "checkout"}], True)


def _asks_through(monkeypatch, model):
    """From here on every provider is this pretend one."""
    import langchain_anthropic._client_utils as claude
    import langchain_openai.chat_models._client_utils as others

    from sniffdog import llm

    for k, v in {**{p.env: "pretend" for p in llm.PROVIDERS.values()}, **model.behind_a_proxy(), **model.local()}.items():
        monkeypatch.setenv(k, v)
    for m in (claude, others):  # a connection that an earlier test made knows another proxy
        for kept in vars(m).values():
            if hasattr(kept, "cache_clear"):
                kept.cache_clear()


@pytest.mark.parametrize("spec", ["openai:gpt-5.4-mini", "groq:openai/gpt-oss-120b", "openrouter:openai/gpt-oss-120b", "google:gemini-3-flash",
                                  "opencode:gpt-5.4", "anthropic:claude-haiku-5-5", "local:pretend-model"])
def test_what_an_answer_costs_is_known_also_when_it_streams(spec, monkeypatch):
    """In the chat every answer streams. Without the count the chat showed 0 tokens, and a budget never ended anything."""
    from sniffdog import llm

    with Provider(["It ran out of memory."]) as model:
        _asks_through(monkeypatch, model)
        whole = None
        for chunk in llm.build_model(spec).stream("why?"):
            whole = chunk if whole is None else whole + chunk
        assert whole.usage_metadata and whole.usage_metadata["input_tokens"] == 100 and whole.usage_metadata["output_tokens"] >= 10


@pytest.mark.parametrize("streams", [True, False])
@pytest.mark.parametrize("began", ["gemini", "another model"])
def test_gemini_gets_its_signatures_back(streams, began, monkeypatch):
    """Since version 3 it refuses the next question unless what it signed comes back with the call: every look at the cluster ended there."""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    from sniffdog import llm

    def look(where: str) -> str:
        """Look at a namespace."""

    calls = [("look", {"where": "shop"}), ("look", {"where": "kube-system"})]
    with Provider([calls, calls[:1], "It ran out of memory."]) as model:
        _asks_through(monkeypatch, model)
        chat = llm.build_model("google:gemini-3.5-flash-lite").bind_tools([look])

        def ask(said):
            if not streams:
                return chat.invoke(said)
            whole = None
            for chunk in chat.stream(said):
                whole = chunk if whole is None else whole + chunk
            return AIMessage(**{k: getattr(whole, k) for k in ("content", "tool_calls", "additional_kwargs", "id")})

        said = [HumanMessage("why?")]
        if began == "another model":  # it answered first and failed: Gemini goes on in the middle
            said += [AIMessage("", tool_calls=[{"name": "look", "args": {"where": "shop"}, "id": "toolu_1"}]), ToolMessage("web died", tool_call_id="toolu_1")]
        for _ in range(3):
            answer = ask(said)
            said += [answer, *(ToolMessage("web died", tool_call_id=c["id"]) for c in answer.tool_calls)]
            keep = JsonPlusSerializer()  # a session is saved after every step
            said = [keep.loads_typed(keep.dumps_typed(m)) for m in said]
        assert said[-1].text == "It ran out of memory." and len(model.asked) == 3
        sent = [c.get("extra_content") for m in model.asked[-1][2]["messages"] for c in m.get("tool_calls") or []]
        sent = sent[1:] if began == "another model" else sent
        assert [bool(x) for x in sent] == [True, False, True]  # the first of each step, as they came


def test_an_older_gemini_is_sent_nothing_it_does_not_know(monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from sniffdog import llm

    said = [HumanMessage("why?"), AIMessage("", tool_calls=[{"name": "look", "args": {}, "id": "c1"}]), ToolMessage("web died", tool_call_id="c1")]
    monkeypatch.setenv("GOOGLE_API_KEY", "pretend")
    for name, signed in (("gemini-2.5-flash-lite", False), ("models/gemini-2.5-pro", False), ("gemma-4-27b-it", False), ("gemini-3.8-flash", True),
                         ("gemini-4-hydrogen", True), ("models/gemini-3.5-flash-lite", True), ("gemini-helium", True)):
        sent = llm.build_model(f"google:{name}")._get_request_payload(said)
        assert ("extra_content" in sent["messages"][1]["tool_calls"][0]) is signed, name


@pytest.mark.parametrize("code, said, expected", [
    (413, "Request too large for model `openai/gpt-oss-120b` in organization `org_01` service tier `on_demand` on tokens per minute (TPM): Limit 8000, "
          "Requested 9713, please reduce your message size and try again.", "lets this key send 8,000 tokens a minute, and this question alone needs 9,713"),
    (429, "Request too large for gpt-5.4-mini in organization org-1 on tokens per min (TPM): Limit 30000, Requested 41000.", "needs 41,000: waiting doesn't help"),
    (429, "Rate limit reached for model `openai/gpt-oss-120b` on tokens per day (TPD): Limit 200000, Used 199000, Requested 6000. Please try again in 36m12s.",
     "limit for one day is reached (it says: try again in 36m12s). Until then another model works"),
    (429, "Rate limit reached for model `openai/gpt-oss-120b` on tokens per minute (TPM): Limit 8000, Used 7000, Requested 3000. Please try again in 15.2s.",
     "is rate limiting this key. Wait a moment")])
def test_a_limit_says_whether_waiting_helps(code, said, expected):
    import httpx2
    import openai

    from sniffdog.llm import explain_failure

    body = {"message": said, "type": "tokens", "code": "rate_limit_exceeded"}
    asked = httpx2.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    words = explain_failure(openai.APIStatusError(said, response=httpx2.Response(code, request=asked, json={"error": body}), body=body))
    assert expected in words and words.startswith("Groq")
