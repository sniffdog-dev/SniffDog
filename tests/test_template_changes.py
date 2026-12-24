"""Typed pod-template changes: command and args, probes, scheduling, rollout strategy."""

import asyncio

import pytest
from pydantic import ValidationError

from backend.harness import Action, ActionKind, FixContract, FixMemory
from backend.harness.contract import ContainerPatch, SchedulingPatch, StrategyPatch
from backend.harness.masking import MARK
from backend.harness.policy import Policy
from backend.harness.wording import change_lines

from .kube_fakes import shop
from .test_rollback import executor, harness, referee, submission


def run(coro):
    return asyncio.run(coro)


def contract(*actions, source="runbook", cid="fc_tmpl000001", metric="error_rate"):
    return FixContract(id=cid, incident_id="p1", entity_id="k8s/shop/checkout", hypothesis="the setup is wrong",
                       source=source, actions=list(actions), expectations=[
                           {"metric": metric, "comparator": "drop_pct", "value": 15, "within_seconds": 300}])


def patch(**fields):
    return Action(kind=ActionKind.PATCH_CONTAINER, target="checkout", namespace="shop",
                  container_patch=ContainerPatch(container="app", **fields))


def scheduling(**fields):
    return Action(kind=ActionKind.PATCH_SCHEDULING, target="checkout", namespace="shop",
                  scheduling=SchedulingPatch(**fields))


def strategy(**fields):
    return Action(kind=ActionKind.PATCH_STRATEGY, target="checkout", namespace="shop", strategy=StrategyPatch(**fields))


def template(cluster):
    return cluster.get("deployment", "checkout")["spec"]["template"]["spec"]


READY = {"http_get": {"path": "/ready", "port": 8080}, "period_seconds": 5}


def test_the_typed_changes_are_validated():
    assert ContainerPatch(container="app", args=[]).args == []  # clear them
    assert ContainerPatch(container="app", probes={"liveness": None}).probes == {"liveness": None}
    for bad in ({"probes": {"liveness": {}}}, {"probes": {"liveness": {"tcp_port": 1, "grpc_port": 2}}},
                {"probes": {"startup": {"http_get": {"port": 80, "host": "169.254.169.254"}}}},
                {"probes": {"ready": {"tcp_port": 80}}}):
        with pytest.raises(ValidationError):
            ContainerPatch(container="app", **bad)
    for bad in ({}, {"affinity": {"nodeSelector": {}}}, {"tolerations": [{"operator": "Sometimes"}]}):
        with pytest.raises(ValidationError):
            SchedulingPatch(**bad)
    for bad in ({"type": "BlueGreen"}, {"type": "Recreate", "max_surge": 1},
                {"type": "RollingUpdate", "max_surge": 0, "max_unavailable": 0},
                {"type": "RollingUpdate", "max_surge": "lots"}):
        with pytest.raises(ValidationError):
            StrategyPatch(**bad)
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.PATCH_SCHEDULING, target="checkout")


@pytest.mark.parametrize("action,why", [
    (patch(args=["--password", "hunter2"]), "credential"),
    (patch(command=["/app", f"--token={MARK}"]), "REDACTED"),
    (patch(env={"URL": f"postgres://{MARK}@db/shop"}), "REDACTED"),
    (patch(env={"URL": "postgres://app:hunter2@db/shop"}), "credential"),
    (patch(probes={"liveness": {"exec": ["redis-cli", "-a", "hunter2", "ping"]}}), "credential"),
    (scheduling(tolerations=[{"operator": "Exists"}]), "every taint"),
    (scheduling(tolerations=[{"key": "node-role.kubernetes.io/control-plane", "operator": "Exists"}]), "control plane"),
    (scheduling(tolerations=[{"key": "node.kubernetes.io/unschedulable", "operator": "Exists"}]), "cordon"),
    (scheduling(node_selector={"node-role.kubernetes.io/master": ""}), "control plane"),
    (scheduling(affinity={"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
        {"matchExpressions": [{"key": "node-role.kubernetes.io/control-plane", "operator": "Exists"}]}]}}}),
     "control plane"),
])
def test_policy_keeps_credentials_and_the_control_plane_out(action, why):
    assert any(why in v for v in Policy().violations(contract(action))), Policy().violations(contract(action))


def test_an_ordinary_change_passes_policy():
    assert Policy().violations(contract(patch(args=["--port", "8080"], probes={"readiness": READY}))) == []


CHANGES = [
    patch(command=["/app"], args=["serve", "--port=8080"]),
    patch(probes={"readiness": READY, "liveness": None}),
    scheduling(node_selector={"disk": "ssd", "zone": None}, tolerations=[{"key": "gpu", "operator": "Exists"}],
               affinity={"podAntiAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": []}}),
    scheduling(affinity={}),
    strategy(type="RollingUpdate", max_surge=1, max_unavailable=0),
    strategy(type="Recreate"),
]


@pytest.mark.parametrize("action", CHANGES, ids=lambda a: a.kind.value)
def test_each_change_is_dry_run_applied_and_undone(action):
    cluster = shop(nodeSelector={"zone": "a"}, affinity={"nodeAffinity": {"preferred": []}})
    container = cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]
    container.update(args=["--old"], livenessProbe={"tcpSocket": {"port": 1}})
    before = cluster.get("deployment", "checkout")["spec"]
    ex = executor(cluster)
    action = run(ex.prepare_action(action))
    snap = run(ex.snapshot(action))
    assert run(ex.dry_run(action, snap)).ok and run(ex.dry_run_rollback(action, snap)).ok
    assert not cluster.writes and cluster.get("deployment", "checkout")["spec"] == before

    applied = run(ex.apply(action, snap))
    assert applied.ok, applied.detail
    assert cluster.get("deployment", "checkout")["spec"] != before
    assert run(ex.rollback(action, snap)).ok
    assert cluster.get("deployment", "checkout")["spec"] == before


def test_what_each_change_writes():
    cluster = shop(nodeSelector={"zone": "a"})
    ex = executor(cluster)
    for action in (patch(args=["serve"], probes={"readiness": READY}),
                   scheduling(node_selector={"zone": None, "disk": "ssd"}),
                   strategy(type="Recreate")):
        assert run(ex.apply(action, run(ex.snapshot(action)))).ok
    spec = cluster.get("deployment", "checkout")["spec"]
    pod = spec["template"]["spec"]
    assert pod["containers"][0]["args"] == ["serve"]
    assert pod["containers"][0]["readinessProbe"] == {"httpGet": {"path": "/ready", "port": 8080}, "periodSeconds": 5}
    assert pod["nodeSelector"] == {"disk": "ssd"} and spec["strategy"] == {"type": "Recreate"}


@pytest.mark.parametrize("action", [patch(args=["serve"]), scheduling(node_selector={"disk": "ssd"}),
                                    strategy(type="Recreate")], ids=["args", "scheduling", "strategy"])
def test_nothing_is_written_over_a_change_made_meanwhile(action):
    cluster = shop()
    ex = executor(cluster)
    snap = run(ex.snapshot(action))
    spec = cluster.objects[("deployment", "shop", "checkout")]["spec"]
    spec["template"]["spec"]["containers"][0]["args"] = ["hotfix"]
    spec["template"]["spec"]["nodeSelector"] = {"hotfix": "yes"}
    spec["strategy"] = {"type": "RollingUpdate"}
    result = run(ex.apply(action, snap))
    assert not result.ok and "changed" in result.detail and not cluster.writes


def test_the_person_sees_the_new_values_and_what_they_replace():
    cluster = shop()
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]["args"] = [
        "--token", "hunter2"]
    ex = executor(cluster)
    actions = [run(ex.prepare_action(a)) for a in (
        patch(args=["serve"], probes={"liveness": None, "readiness": READY}),
        scheduling(node_selector={"disk": "ssd"}, tolerations=[]),
        strategy(type="Recreate"))]
    said = "\n".join(change_lines(contract(*actions).model_dump(mode="json")))
    for wanted in ('args become ["serve"]', "liveness probe removed", "/ready", "disk=ssd", "tolerations become []",
                   "strategy becomes Recreate", "replaces"):
        assert wanted in said, (wanted, said)
    assert "hunter2" not in said


def test_every_pod_template_change_can_be_tested_on_a_copy_but_a_strategy():
    from backend.harness.causal import TWO_ARM, choose_design

    assert choose_design(contract(patch(args=["serve"]))) == TWO_ARM
    assert choose_design(contract(scheduling(node_selector={"disk": "ssd"}))) == TWO_ARM
    assert choose_design(contract(strategy(type="Recreate"))) is None
    assert contract(patch(args=["serve"])).copy_testable and not contract(strategy(type="Recreate")).copy_testable


def test_only_the_copy_under_test_gets_the_change():
    cluster = shop()
    ex = executor(cluster)
    c = contract(patch(args=["serve"]), scheduling(node_selector={"disk": "ssd"}))
    snaps = {str(i): run(ex.snapshot(a)) for i, a in enumerate(c.actions)}
    arms = run(ex.create_arms(c, snaps, "two_arm", replicas=1))
    copy = cluster.get("deployment", arms["treatment"]["name"])["spec"]["template"]["spec"]
    same = cluster.get("deployment", arms["control"]["name"])["spec"]["template"]["spec"]
    assert copy["containers"][0]["args"] == ["serve"] and copy["nodeSelector"] == {"disk": "ssd"}
    assert "args" not in same["containers"][0] and "nodeSelector" not in same
    assert "args" not in template(cluster)["containers"][0]


def test_a_command_that_turns_the_copy_into_a_worker_is_not_copied():
    cluster = shop()
    ex = executor(cluster)
    c = contract(patch(command=["celery", "worker"]))
    result = run(ex.dry_run_arms(c, {"0": run(ex.snapshot(c.actions[0]))}, "two_arm", replicas=1))
    assert not result.ok and "celery" in result.detail


@pytest.mark.parametrize("action", [patch(args=["serve"]), patch(probes={"readiness": READY}),
                                    scheduling(node_selector={"disk": "ssd"}), strategy(type="Recreate")],
                         ids=["args", "probe", "scheduling", "strategy"])
def test_none_of_them_is_ever_approved_automatically(action):
    from backend.harness.memory import ClassStats
    from backend.harness.policy import AutonomyPolicy

    from .harness_helpers import prediction

    cluster, mem = shop(), FixMemory()
    mem.class_stats = lambda fix_class: ClassStats(fix_class, 20, 20, 0, 0.99)
    h = harness(cluster, mem, autonomy=AutonomyPolicy(max_level="canary_auto"))
    c = contract(action).model_copy(update={"risk": "low"})
    mem.record_incident(prediction(entity_name="checkout", entity_id="k8s/shop/checkout"))
    mem.add_proposed(c)
    assert run(h.execute(c.id)).status == "awaiting_approval"
    assert not cluster.writes


def test_what_has_worked_often_enough_may_start_on_copies_by_itself_and_only_there():
    from backend.harness.memory import ClassStats
    from backend.harness.policy import AutonomyPolicy

    from .harness_helpers import prediction

    for on_copies in (True, False):
        cluster, mem = shop(), FixMemory()
        mem.class_stats = lambda fix_class: ClassStats(fix_class, 20, 20, 0, 0.99)
        if not on_copies:  # nobody sends it anything, as with a queue worker: a copy would do real work twice
            del cluster.objects[("service", "shop", "checkout")]
        h = harness(cluster, mem, autonomy=AutonomyPolicy(max_level="canary_auto"))
        c = contract(patch(env={"MODE": "careful"})).model_copy(update={"risk": "low"})
        mem.record_incident(prediction(entity_name="checkout", entity_id="k8s/shop/checkout"))
        mem.add_proposed(c)
        report = run(h.execute(c.id))
        if on_copies:
            assert report.status == "finished" and mem.get_attempt(c.id).approved_by == "autonomy:canary_auto"
        else:
            assert report.status == "awaiting_approval" and not cluster.writes
            assert "without a person only a test on copies may start" in "; ".join(report.reasons), report.reasons


# ── a change that cannot be copied: approval applies it, and it is never called proven ──

def test_a_strategy_change_says_that_approving_it_changes_production():
    ref, agent, cluster = referee()
    r = run(ref.submit(submission(strategy={"type": "Recreate"}), agent))
    assert r["status"] == "awaiting_approval" and r["verification"] == "canary"
    assert r["tested_on_copy"] is False and not cluster.writes
    view = ref.view(r["submission_id"])
    assert view["on_copy"] is False and "can't be tested on a copy" in view["sentence"]


def test_an_improvement_that_was_not_tested_on_a_copy_is_never_called_proven():
    from backend.harness.receipts import build, render_markdown
    from sniffdog import look

    class Better:
        def __init__(self, cluster):
            self.cluster = cluster

        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            recreate = (self.cluster.get("deployment", "checkout")["spec"].get("strategy") or {}).get("type")
            return 2.0 if recreate == "Recreate" else 40.0

    cluster = shop()
    ref, agent, cluster = referee(cluster, metrics=Better(cluster))
    r = run(ref.submit(submission(strategy={"type": "Recreate"}), agent))
    out = run(ref.approve(r["submission_id"], "alice", changes_production=True))
    view = out["verdict"]
    assert out["outcome"] == "confirmed" and out["production_touched"] is True
    assert view["words"] == "improved" and view["sentence"].startswith("Improved:")
    assert "proven" not in view["sentence"].lower().replace("not proof", "")
    attempt = ref.harness.memory.get_attempt(r["contract_id"])
    report = render_markdown(build(attempt, None))
    assert "not tested on a copy" in report
    assert look.proof(view, build(attempt, None)).startswith("### Sniffdog test: improved, not tested on a copy")
    assert ref.scorecard()["agent:bits"]["proven"] == 0


def test_a_strategy_change_that_does_not_help_is_undone():
    ref, agent, cluster = referee()
    r = run(ref.submit(submission(strategy={"type": "Recreate"}), agent))
    out = run(ref.approve(r["submission_id"], "alice", changes_production=True))
    assert out["outcome"] in ("refuted", "aborted")
    assert "strategy" not in cluster.get("deployment", "checkout")["spec"]
    assert cluster.writes[0][2] != cluster.writes[-1][2]


def test_the_chat_dialog_never_starts_a_change_to_production(monkeypatch):
    """The person is given the command for their own terminal instead."""
    from sniffdog import ask_person

    ref, agent, _ = referee()
    r = run(ref.submit(submission(strategy={"type": "Recreate"}), agent))
    assert ask_person.direct_only(ref.view(r["submission_id"]))
    assert not ask_person.direct_only({"on_copy": True, "outcome": "awaiting_approval"})


def test_the_agent_can_name_each_change():
    from backend.harness.collab import change_keys
    from sniffdog.guard_context import change_words
    from sniffdog.mcp import submitted_keys

    c = contract(patch(args=["serve"], probes={"liveness": None}))
    assert change_keys(c) == ["app:args", "app:probe:liveness"] == submitted_keys(
        [{"container": "app", "args": ["serve"], "probes": {"liveness": None}}])
    s = contract(scheduling(node_selector={"disk": "ssd"}), strategy(type="Recreate"))
    assert change_keys(s) == ["scheduling:nodeSelector.disk", "strategy"] == submitted_keys(
        [], scheduling={"node_selector": {"disk": "ssd"}}, strategy={"type": "Recreate"})
    words = change_words(c.model_dump(mode="json"))
    assert "args" in words and "liveness probe" in words
    assert "scheduling" in change_words(s.model_dump(mode="json"))


def test_the_built_in_agent_can_propose_args(monkeypatch):
    """The tool's schema must take them: LangChain reserves the name ``args``."""
    from langchain_core.tools import tool as as_tool

    from sniffdog.agent import Session, build_tools

    class Backend:
        payloads = []

        def ensure_agent(self, name):
            pass

        def referee_submit(self, payload, agent):
            self.payloads.append(payload)
            return {"submission_id": "sub_1"}

    b = Backend()
    tools, _ = build_tools(Session(backend=b))
    propose = as_tool(next(t for t in tools if t.__name__ == "propose_change"))
    run(propose.ainvoke({"namespace": "shop", "deployment": "checkout", "container": "app", "metric": "error_rate",
                         "direction": "down", "min_effect_pct": 15, "why": "wrong flag", "command_args": ["serve"]}))
    assert b.payloads[0]["change"] == [{"container": "app", "args": ["serve"]}]
