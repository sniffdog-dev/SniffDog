"""What the chat with a real open model on a real cluster brought to light."""

import time
from types import SimpleNamespace as NS

import pytest

from sniffdog import cluster, llm, timeline_cli


def served(monkeypatch, answers, loads=None):
    """A server on this machine that answers these paths. ``loads``: what /api/ps says once the model was asked for."""
    asked = []

    def nearby(url, timeout):
        path = url.removeprefix("http://127.0.0.1:11434")
        said = answers.get(path)
        return NS(status_code=200 if said is not None else 404, json=lambda: said)

    class Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def post(self, url, json):
            asked.append((url, json))
            answers.update(loads or {})

    monkeypatch.setattr(llm, "nearby", nearby)
    monkeypatch.setattr(llm, "httpx", NS(Client=Client, HTTPError=Exception))
    monkeypatch.setenv("SNIFFDOG_LOCAL_URL", "http://127.0.0.1:11434/v1")
    return asked


@pytest.mark.parametrize("answers, n", [
    ({"/api/ps": {"models": [{"name": "qwen3:8b", "context_length": 4096}, {"name": "other", "context_length": 9}]}}, 4096),  # Ollama
    ({"/props": {"default_generation_settings": {"n_ctx": 8192}}}, 8192),  # llama.cpp
    ({"/v1/models": {"data": [{"id": "qwen3:8b", "max_model_len": 40960}]}}, 40960),  # vLLM
    ({"/api/v0/models": {"data": [{"id": "qwen3:8b", "loaded_context_length": 4096}]}}, 4096),  # LM Studio
    ({"/v1/models": {"data": [{"id": "qwen3:8b"}]}}, None), ({}, None)])
def test_how_much_a_model_on_this_machine_reads_is_asked_of_its_server(monkeypatch, answers, n):
    served(monkeypatch, answers)
    assert llm.room("local:qwen3:8b") == n and llm.room("anthropic:claude-haiku-5-5") is None


def test_ollama_knows_it_once_the_model_is_loaded(monkeypatch):
    asked = served(monkeypatch, {"/api/ps": {"models": []}}, {"/api/ps": {"models": [{"name": "llama4:latest", "context_length": 4096}]}})
    assert llm.too_little_room("local:llama4") == "" and not asked  # looking alone loads nothing
    why = llm.too_little_room("local:llama4", load=True)
    assert "llama4 on this machine reads only 4,096 tokens at once" in why and "OLLAMA_CONTEXT_LENGTH=32000 ollama serve" in why
    assert asked == [("http://127.0.0.1:11434/api/generate", {"model": "llama4"})]


def test_such_a_model_is_not_asked_at_all(monkeypatch):
    """It would answer that there was no question."""
    served(monkeypatch, {"/api/ps": {"models": [{"name": "qwen3:8b", "context_length": 4096}]}})
    monkeypatch.setenv("GROQ_API_KEY", "pretend")
    chain = llm.make_chain(["local:qwen3:8b", "groq:openai/gpt-oss-120b"])
    assert chain.primary_spec == "groq:openai/gpt-oss-120b" and "reads only 4,096 tokens" in chain.skipped[0]
    assert chain.notes[0].startswith("Not used: qwen3:8b on this machine")  # what stayed on this machine now leaves it: said
    with pytest.raises(Exception, match="without having seen your question"):
        llm.make_chain(["local:qwen3:8b"])


def test_the_first_model_of_the_chain_is_loaded_before_anybody_asks(monkeypatch):
    small = {"/api/ps": {"models": [{"name": "qwen3:8b", "context_length": 4096}]}}
    asked = served(monkeypatch, {"/api/ps": {"models": []}}, small)
    assert llm.make_chain(["local:qwen3:8b"]).primary_spec == "local:qwen3:8b" and not asked  # looking alone loads nothing
    with pytest.raises(Exception, match="reads only 4,096 tokens"):
        llm.make_chain(["local:qwen3:8b"], warm=True)
    asked = served(monkeypatch, {"/api/ps": {"models": []}}, small)
    monkeypatch.setenv("GROQ_API_KEY", "pretend")
    assert llm.make_chain(["groq:openai/gpt-oss-120b", "local:qwen3:8b"], warm=True).fallbacks and not asked  # a fallback is not


def test_the_instructions_have_no_blanks_a_model_could_copy():
    from sniffdog import playbook

    text = next(v for v in vars(playbook).values() if isinstance(v, str) and "Answer in under 100 words" in v)
    assert "<the" not in text and "<what" not in text


def test_logs_a_node_does_not_hand_out_do_not_make_the_cluster_unreachable():
    class Refused(Exception):
        status, reason = 500, "Internal Server Error"

    def read(*a, **kw):
        raise Refused()

    c = cluster.ClusterReader.__new__(cluster.ClusterReader)
    c._down, c._clients = None, lambda: (NS(read_namespaced_pod_log=read), None)
    with pytest.raises(cluster.ToolProblem) as said:
        c.logs("web-1", "shop")
    text = str(said.value)
    assert "logs of shop/web-1 can't be read now" in text and "The cluster itself answers" in text and "Go on without them" in text
    assert c._down is None


def test_a_rollout_by_anybody_is_a_change(monkeypatch):
    now = time.time()

    def rs(rev, image, ago, name="web"):
        return {"metadata": {"name": f"{name}-{rev}aaaaaaa", "namespace": "shop", "annotations": {"deployment.kubernetes.io/revision": str(rev)},
                             "creationTimestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago)),
                             "ownerReferences": [{"kind": "Deployment", "name": name}]},
                "spec": {"replicas": 1, "template": {"metadata": {}, "spec": {"containers": [{"name": "app", "image": image}]}}}}

    apps = NS(list_namespaced_replica_set=lambda ns: {"items": [rs(1, "web:1", 9000), rs(2, "web:2", 600), rs(3, "web:3", 300)]})
    monkeypatch.setattr(timeline_cli.kit, "kube", lambda quiet=False: NS(apps=apps))
    ours = {"at": now - 310, "kind": "try.armed", "ref": "ch_1", "workload": "shop/web", "words": "image web:2 → web:3", "by": "me"}
    monkeypatch.setattr(timeline_cli, "events", lambda since, namespaces=None: [ours])
    rows, note = timeline_cli.found(now - 3600, ["shop"], cluster=True)
    assert [(r["kind"], r["workload"]) for r in rows] == [("rollout", "shop/web"), ("try.armed", "shop/web")] and not note  # each change once
    assert "web:1" in rows[0]["words"] and "web:2" in rows[0]["words"]


def test_without_a_cluster_the_records_are_told_all_the_same(monkeypatch):
    def nothing(quiet=False):
        raise RuntimeError("no cluster")

    monkeypatch.setattr(timeline_cli.kit, "kube", nothing)
    monkeypatch.setattr(timeline_cli, "events", lambda since, namespaces=None: [{"at": 1.0, "kind": "death", "ref": "", "workload": "shop/web", "words": "OOMKilled"}])
    assert [r["kind"] for r in timeline_cli.found(0, cluster=True)[0]] == ["death"]


def test_a_new_version_alone_is_no_incident():
    from sniffdog import reports

    story = [{"at": 1.0, "kind": "rollout", "ref": "", "workload": "shop/web", "words": "image web:1 → web:2", "by": ""}]
    assert reports.postmortem("shop/web", {"casualties": []}, story, "kind-dev", 100.0) is None
    died = {"at": 50.0, "kind": "death", "ref": "", "workload": "shop/web", "words": "OOMKilled", "by": ""}
    said = reports.postmortem("shop/web", {"casualties": []}, [*story, died], "kind-dev", 100.0)
    assert "image web:1 → web:2" in said and said.index("web:2") < said.index("OOMKilled", said.index("web:2"))


# ── a broken workload in a cluster without metrics ───────────────────────────

def _submitted(seen, metric="restart_count", problems=("crash loop",), tells=True):
    """What the referee makes of a claim, where this much can be read."""
    from backend.harness.referee import Refused

    from .test_referee import run
    from .test_rollback import referee, submission

    ref, _, _ = referee()

    async def observable(entity): return list(seen)
    async def health(sub, there): return NS(problems=list(problems), oom_killed=False, to_dict=dict) if problems else NS(problems=[])
    async def cannot(contract, there): return not tells

    ref.harness._observable, ref._health, ref._health_cannot_tell = observable, health, cannot
    ref._copy_shows_nothing = lambda contract, there: None
    from backend.harness.referee import Claim

    sub = submission(rollback=True).model_copy(update={"claim": Claim(metric=metric, direction="down", min_effect_pct=20)})
    try:
        return run(ref.submit(sub, NS(handle="chat")))
    except Refused as no:
        return {"refused": str(no)}


def test_a_crash_loop_needs_no_prometheus_to_be_judged():
    """"Undo the last rollout" was blocked for want of a restart count, and the chat could only offer the same again."""
    said = _submitted(["health"])
    assert said["status"] == "awaiting_approval" and said["defaults"]["claim"]["metric"] == "health"
    assert said["defaults"]["why"].startswith("restart count can't be read here, so the test is judged on what Kubernetes itself shows")


def test_a_claim_that_can_be_read_stays_what_it_is():
    assert _submitted(["health", "restart_count"])["defaults"] == {}


# ── killed now and then: a test of minutes sees no restart (Claude Haiku 5.5 and Gemini 3.5 Flash-Lite both counted restarts) ──

def _killed(change, seen=("health", "restart_count", "memory_usage"), **health):
    from backend.harness.health import Health
    from backend.harness.referee import Claim

    from .test_referee import run
    from .test_rollback import referee, submission

    ref, _, _ = referee()
    now = Health(**{"restarts": {"payments-1/app": 14}, "oom_killed": True, "interval": 6000.0, **health})

    async def observable(entity): return list(seen)
    async def there(sub, observable): return now

    ref.harness._observable, ref._health = observable, there
    said = run(ref.submit(submission(**change).model_copy(update={"claim": Claim(metric="restart_count", direction="down", min_effect_pct=50)}), NS(handle="chat")))
    return said, ref.view(said["submission_id"]), ref.harness.memory.get_attempt(said["contract_id"]).contract.expectations[0]


LIMIT = {"change": [{"container": "app", "resources": {"limits": {"memory": "512Mi"}}}]}


def test_a_fix_for_memory_kills_is_judged_on_memory_and_not_on_a_restart_that_will_not_come():
    said, view, expects = _killed(LIMIT)
    assert said["status"] == "awaiting_approval" and (expects.metric, expects.value) == ("memory_usage", 15.0) and "objections" not in view
    assert said["defaults"]["claim"]["metric"] == "memory_usage"
    assert "would most likely not restart during a test (it restarts about every 100 minutes)" in said["defaults"]["why"]


@pytest.mark.parametrize("change, more", [
    (LIMIT, {"seen": ("health", "restart_count")}),  # its memory can't be read
    (LIMIT, {"oom_killed": False}),  # it ends for another reason
    ({"change": [{"container": "app", "probes": {"liveness": {"tcp_port": 8080}}}]}, {})])  # that has nothing to do with memory
def test_where_memory_says_nothing_either_whoever_approves_reads_it_first(change, more):
    said, view, expects = _killed(change, **more)
    assert expects.metric == "restart_count" and said["defaults"] == {}
    assert "counting restarts would show nothing" in view["objections"][0] and view["objections"] == said["objections"]


@pytest.mark.parametrize("often", [{"dying": ["payments-1/app"]}, {"broken": ["CrashLoopBackOff"]}, {"restarts": {"payments-1/app": 0}}])
def test_what_dies_right_after_it_starts_can_be_judged_on_its_restarts(often):
    said, view, expects = _killed(LIMIT, **often)
    assert expects.metric == "restart_count" and said["defaults"] == {} and "objections" not in view


def test_the_card_of_the_chat_shows_what_speaks_against_the_test():
    from sniffdog.agent import Session, change_description

    from .test_agent import CONTRACT

    b = NS(referee_contract=lambda sid: CONTRACT, referee_view=lambda sid: {"on_copy": True, "copies": {"copies": 2}, "objections": ["The limit was too low on 3 of the last 7 days."]},
           missing_rights=lambda c, on: "")
    card = change_description(Session(backend=b, cluster=None), "Test")({"args": {"submission_id": "sub_1"}}, None, None)
    assert "  known:      The limit was too low on 3 of the last 7 days.\n" in card


@pytest.mark.parametrize("kw", [{"problems": ()}, {"tells": False}])
def test_where_kubernetes_shows_nothing_it_stays_blocked(kw):
    said = _submitted(["health"], metric="memory_usage", **kw)
    assert said["status"] == "blocked" and "no memory usage data" in said["reason"]


@pytest.mark.parametrize("change, line", [
    ({"rollback": True}, "kubectl -n shop rollout undo deploy/web"),
    ({"rollback": True, "revision": 4}, "kubectl -n shop rollout undo deploy/web --to-revision=4"),
    ({"image": "shop/web:1.4"}, "kubectl -n shop set image deploy/web app=shop/web:1.4"),
    ({"env": {"POOL": "40", "OLD": None}}, "kubectl -n shop set env deploy/web -c app POOL=40 OLD-"),
    ({"limits": {"memory": "768Mi"}}, "kubectl -n shop set resources deploy/web -c app --limits=memory=768Mi"),
    ({"image": "x", "env": {"A": "1"}}, ""), ({"env": {"A": "1; rm -rf ~"}}, ""), ({"env": {"A": "$(id)"}}, ""), ({}, "")])
def test_a_simple_change_as_the_line_a_person_would_type(change, line):
    from sniffdog.agent import as_command

    assert as_command("shop", "web", "app", **change) == line
    if change == {"rollback": True}:
        assert as_command("shop", "statefulset/db", rollback=True) == "kubectl -n shop rollout undo statefulset/db"


def test_the_chat_shows_why_something_can_not_be_tested():
    from sniffdog.ui import summarize_result

    said = '{"status": "blocked", "reason": "no memory usage data for shop/web, so this fix can\'t be measured"}'
    assert summarize_result("propose_change", said) == "can't be tested: no memory usage data for shop/web, so this fix can't be measured"


# ── what changed, beside the pods that fail ──────────────────────────────────

def _reader(pods, sets):
    def rs(name, of, rev, image, ready=0):
        return {"metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": str(rev)}, "ownerReferences": [{"kind": "Deployment", "name": of}]},
                "spec": {"template": {"metadata": {}, "spec": {"containers": [{"name": "app", "image": image}]}}}, "status": {"readyReplicas": ready}}

    def pod(name, of, ready=True, waiting=None, restarts=0):
        state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
        return {"metadata": {"name": name, "ownerReferences": [{"kind": "ReplicaSet", "name": of}]},
                "status": {"phase": "Running", "containerStatuses": [{"ready": ready, "restartCount": restarts, "state": state}]}}

    asked = []

    def list_sets(ns):
        asked.append(ns)
        return {"items": [rs(*s) for s in sets]}

    core = NS(list_namespaced_pod=lambda ns: {"items": [pod(*p) for p in pods]})
    return cluster.ClusterReader(core, NS(list_namespaced_replica_set=list_sets), prometheus_url=""), asked


def test_a_crash_right_after_a_rollout_names_the_rollout():
    """A small model listed the pods and the events, never what had changed, and guessed."""
    sets = [("pay-1", "pay", 1, "pay:1", 3), ("pay-2", "pay", 2, "pay:2"), ("web-9", "web", 9, "web:9", 3)]
    reader, _ = _reader([("pay-1-a", "pay-1"), ("pay-2-b", "pay-2", False, "CrashLoopBackOff", 38), ("web-9-c", "web-9")], sets)
    said = reader.get("pods", "shop").splitlines()
    assert said[0].startswith("CHANGED: the failing pods of pay run its newest version, revision 2") and "pay:1 → pay:2" in said[0]
    assert said[0].endswith("3 pods of the version before are still ready") and len(said) == 4


@pytest.mark.parametrize("pods, sets", [
    ([("web-9-c", "web-9")], [("web-8", "web", 8, "web:8"), ("web-9", "web", 9, "web:9", 3)]),  # nothing fails
    ([("web-9-c", "web-9", False, "ContainerCreating")], [("web-8", "web", 8, "web:8"), ("web-9", "web", 9, "web:9")])])  # it only starts
def test_where_nothing_fails_nothing_more_is_asked(pods, sets):
    reader, asked = _reader(pods, sets)
    assert "CHANGED" not in reader.get("pods", "shop") and not asked


@pytest.mark.parametrize("sets", [
    [("pay-1", "pay", 1, "pay:1")],  # its first version
    [("pay-1", "pay", 1, "pay:1"), ("pay-2", "pay", 2, "pay:2")]])  # pods of the older one fail: the change isn't the cause
def test_a_failure_that_is_older_than_the_change_is_not_blamed_on_it(sets):
    reader, _ = _reader([("pay-1-a", "pay-1", False, "CrashLoopBackOff", 9)], sets)
    assert "CHANGED" not in reader.get("pods", "shop")


# ── a small model that goes round in circles ─────────────────────────────────

def test_a_model_on_this_machine_can_not_write_for_good(monkeypatch, tmp_path):
    """Ollama has no limit of its own. One chat hung for 40 minutes after a "yes": the model never came to an end."""
    monkeypatch.setattr(llm.LLMConfig, "path", staticmethod(lambda: tmp_path / "llm.json"))
    monkeypatch.setenv("SNIFFDOG_LOCAL_URL", "http://127.0.0.1:9/v1")
    sent = llm.build_model("local:qwen3:8b")._get_request_payload([("user", "why?")])
    assert sent["max_completion_tokens"] == sent["extra_body"]["max_tokens"] == llm.LOCAL_ANSWER and "reasoning_effort" not in sent
    llm.LLMConfig(chain=["local:qwen3:8b"], thinking="off").save(tmp_path / "llm.json")
    assert llm.build_model("local:qwen3:8b")._get_request_payload([("user", "why?")])["reasoning_effort"] == "none"


@pytest.mark.parametrize("words, said", [("", "stopped after 4,096 tokens without an answer"), ("It is, it is, it is", "stopped after 4,096 tokens: a small model")])
def test_and_the_chat_says_what_became_of_it(words, said):
    why = llm.unfinished(NS(response_metadata={"finish_reason": "length"}, text=words), False, "local:qwen3:8b")
    assert why.startswith("qwen3:8b was ") and said in why and "/thinking" in why and "sniffdog connect" in why
    assert "Ask for one part of it" in llm.unfinished(NS(response_metadata={"finish_reason": "length"}, text=words), False, "openai:gpt-6")
