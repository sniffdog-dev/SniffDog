""""Resolved" is judged from the Kubernetes API, apart from "improved", and needs no Prometheus."""

import asyncio

import pytest

from backend.harness import Action, ActionKind, FixContract, FixHarness, FixMemory, Outcome
from backend.harness.causal import CausalConfig
from backend.harness.contract import Comparator, ContainerPatch, Expectation
from backend.harness.local import NoMetrics
from backend.harness.wording import change_lines

from .harness_helpers import FakeClock, prediction
from .kube_fakes import replica_set, shop
from .test_rollback import executor, submission

ENTITY = "k8s/shop/checkout"


def run(coro):
    return asyncio.run(coro)


def broken(image="shop/checkout:bad", previous="shop/checkout:1.9", args=None, **kw):
    """A checkout whose current version does not come up, with a working revision behind it."""
    cluster = shop(previous_image=previous, image=image, **kw)
    cluster.kubelet = True
    if args:
        cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]["args"] = args
    return cluster


def harness(cluster, mem, metrics=None, **kw):
    clock = FakeClock()
    return FixHarness(mem, [], metrics or NoMetrics(), executor(cluster), poll_interval=5.0, clock=clock.now,
                      sleep=clock.sleep, causal=CausalConfig(batch_seconds=20, warmup_seconds=10), **kw)


def health(cluster, **kw):
    return run(executor(cluster).health("shop", "checkout", **kw))


def patch(**fields):
    return Action(kind=ActionKind.PATCH_CONTAINER, target="checkout", namespace="shop",
                  container_patch=ContainerPatch(container="app", **fields))


def contract(mem, *actions, source="runbook", cid="fc_res0000001", metric="health", **expect):
    c = FixContract(id=cid, incident_id="p1", entity_id=ENTITY, hypothesis="the current version does not start",
                    source=source, actions=list(actions), expectations=[Expectation(
                        metric=metric, comparator=expect.get("comparator", Comparator.DROP_PCT),
                        value=expect.get("value", 15), within_seconds=300)])
    mem.record_incident(prediction(entity_name="checkout", failure="crash", entity_id=ENTITY))
    mem.add_proposed(c)
    return c


def image(cluster):
    return cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"]


# ── what Kubernetes itself says ──

def test_a_healthy_workload_has_no_problems():
    cluster = shop()
    cluster.kubelet = True
    seen = health(cluster)
    assert seen.problems == [] and seen.available == seen.desired == 2


@pytest.mark.parametrize("break_it,word", [
    (lambda c: None, "ImagePullBackOff"),
    (lambda c: c.objects[("service", "shop", "checkout")]["spec"].update(selector={"app": "typo"},
     ), "no ready endpoints"),
])
def test_what_is_wrong_is_said(break_it, word):
    cluster = broken()
    break_it(cluster)
    kwargs = {"service": "checkout"} if word == "no ready endpoints" else {}
    assert any(word in p for p in health(cluster, **kwargs).problems), health(cluster, **kwargs).problems


def test_a_service_sending_to_a_port_name_nobody_declares_is_a_problem():
    cluster = shop()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["ports"][0]["targetPort"] = "web"
    assert any("'web'" in p for p in health(cluster).problems)


def test_restarts_count_from_where_the_change_began():
    cluster = shop()
    pod = {"metadata": {"name": "checkout-x-1", "namespace": "shop", "labels": {"app": "checkout"}},
           "status": {"containerStatuses": [{"name": "app", "ready": True, "restartCount": 3, "state": {
               "running": {}}, "lastState": {"terminated": {"finishedAt": "2020-01-01T00:00:00Z"}}}]}}
    cluster.pods = [pod]
    assert health(cluster).problems == []  # restarted long ago: not a problem today
    assert any("restarted" in p for p in health(cluster, restarts_before={"checkout-x-1/app": 2}).problems)
    assert health(cluster, restarts_before={"checkout-x-1/app": 3}).problems == []


@pytest.mark.parametrize("kind", ["pod", "endpointslice", "service"])
def test_what_cannot_be_read_is_unknown_never_healthy(kind):
    cluster = shop()
    cluster.forbidden.add(kind)
    assert health(cluster) is None


# ── fixing without Prometheus ──

def test_an_image_fault_is_fixed_and_checked_without_prometheus():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    c = contract(mem, patch(image="shop/checkout:2.1"))
    held = run(h.execute(c.id))
    assert held.status == "awaiting_approval" and not cluster.writes
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED, report.detail
    assert report.resolved is True and "healthy for" in report.resolved_detail
    assert image(cluster) == "shop/checkout:2.1"
    assert mem.get_attempt(c.id).detail["resolved"]["resolved"] is True
    assert not [k for k in cluster.objects if "-sdt" in k[2] or "-sdb" in k[2]]


def test_a_crash_loop_is_rolled_back_tested_on_a_copy_and_promoted(monkeypatch):
    from backend.harness import loop
    from backend.harness.collab import Workspace
    from backend.harness.referee import Referee

    cluster, mem = broken(image="shop/checkout:2.0", args=["crash"]), FixMemory()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    good = replica_set(dep, "2", image="shop/checkout:1.9")
    good["spec"]["template"]["spec"]["containers"][0].pop("args")
    cluster.add("replicaset", good)
    ref = Referee(harness(cluster, mem), workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")

    r = run(ref.submit(submission(rollback=True), agent))  # no claim: nothing to measure but health
    assert r["status"] == "awaiting_approval" and r["defaults"]["claim"]["metric"] == "health"
    out = run(ref.approve(r["submission_id"], "alice"))
    assert out["outcome"] == "confirmed", out["detail"]
    assert out["production_touched"] is False and out["verdict"]["words"] == "proven"
    assert "unchanged copy" in out["verdict"]["sentence"] and not out["verdict"].get("resolved")

    events = []
    ref.harness.subscribe(events.append)
    monkeypatch.setattr(loop, "watch_seconds", lambda before, seen: 600.0)  # as after a real one: the next crash can be minutes away
    promoted = run(ref.promote(r["submission_id"], "alice"))
    assert promoted["promotion"] == "applied"
    assert promoted["verdict"]["resolved"] is True and "Resolved" in promoted["verdict"]["sentence"]
    assert image(cluster) == "shop/checkout:1.9"
    said = [e for e in events if e["type"] == "watching"]  # it is in place, and minutes follow: said once
    assert [e["content"] for e in said] == ["it runs with the change; watched for 10 minutes, until the trouble would have come back"]


def test_a_copy_that_is_no_healthier_than_the_unchanged_one_proves_nothing():
    cluster, mem = broken(), FixMemory()
    c = contract(mem, patch(env={"MODE": "x"}), source="agent")
    report = run(harness(cluster, mem).execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.REFUTED and "never became healthy" in report.detail
    assert image(cluster) == "shop/checkout:bad" and report.resolved is not True


def test_when_the_unchanged_copy_is_healthy_too_nothing_can_be_told():
    cluster, mem = broken(), FixMemory()
    calls = []
    cluster.why_broken = lambda pod: None if any(c.get("env") for c in pod["containers"]) or len(calls) > 0 \
        else "ImagePullBackOff"
    h = harness(cluster, mem)
    c = contract(mem, patch(env={"MODE": "x"}), source="agent")
    report = run(h.execute(c.id))
    assert report.status == "awaiting_approval"
    calls.append(1)  # it heals on its own before the test runs
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.INCONCLUSIVE and "healthy too" in report.detail


def test_health_cannot_judge_a_workload_that_looks_fine():
    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    report = run(harness(cluster, mem).execute(contract(mem, patch(env={"MODE": "x"})).id, approved_by="alice"))
    assert report.status == "held" and "nothing wrong" in report.detail and not cluster.writes


def test_health_that_cannot_be_read_holds_the_fix():
    cluster, mem = broken(), FixMemory()
    cluster.forbidden.add("pod")
    report = run(harness(cluster, mem).execute(contract(mem, patch(image="a:2")).id, approved_by="alice"))
    assert report.status == "held" and not cluster.writes


@pytest.mark.parametrize("fields", [{"probes": {"liveness": None}}, {"command": ["sleep", "infinity"]},
                                    {"args": ["-f", "/dev/null"], "command": ["tail"]},
                                    {"command": ["sh", "-c", "while true; do sleep 30; done"]},
                                    {"probes": {"readiness": {"exec": ["true"]}}}],
                         ids=["no probe", "sleep", "tail", "loop", "true probe"])
def test_switching_the_check_or_the_program_off_is_never_a_fix(fields):
    cluster, mem = broken(), FixMemory()
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0][
        "livenessProbe"] = {"tcpSocket": {"port": 8080}}
    report = run(harness(cluster, mem).execute(contract(mem, patch(**fields)).id, approved_by="alice"))
    assert report.status == "held" and "health can't judge" in report.detail and not cluster.writes


def test_a_change_that_makes_it_worse_is_undone_at_once():
    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    cluster.why_broken = lambda pod: ("CrashLoopBackOff" if "crash" in (pod["containers"][0].get("args") or [])
                                      else None)

    class Errors:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 40.0

    h = harness(cluster, mem, metrics=Errors())
    c = contract(mem, Action(kind=ActionKind.PATCH_STRATEGY, target="checkout", namespace="shop",
                             strategy={"type": "Recreate"}), metric="error_rate")
    cluster.patch("deployment", "checkout", "shop", {"spec": {"replicas": 2}})

    real_apply = h.executor.apply

    async def apply_then_crash(action, snap):
        result = await real_apply(action, snap)
        cluster.why_broken = lambda pod: "CrashLoopBackOff"
        return result

    h.executor.apply = apply_then_crash
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.ABORTED and "CrashLoopBackOff" in report.detail
    assert "strategy" not in cluster.get("deployment", "checkout")["spec"]


def test_improved_is_not_resolved_while_something_still_fails():
    cluster, mem = broken(), FixMemory()

    class Better:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            return 10.0 if image(cluster) != "shop/checkout:bad" else 90.0

    cluster.why_broken = lambda pod: "ImagePullBackOff" if "bad" in pod["containers"][0]["image"] else (
        "CrashLoopBackOff")
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["replicas"] = 2
    h = harness(cluster, mem, metrics=Better())
    h.health_abort = False  # the new crash would otherwise be undone at once
    report = run(h.execute(contract(mem, patch(image="a:2"), metric="cpu_usage").id, approved_by="alice",
                           force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is False
    assert "CrashLoopBackOff" in report.resolved_detail


def test_errors_that_continue_are_not_resolved_even_when_every_pod_is_ready():
    cluster, mem = broken(), FixMemory()

    class StillFailing:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 40.0 if image(cluster) == "shop/checkout:bad" else 20.0

    h = harness(cluster, mem, metrics=StillFailing())
    report = run(h.execute(contract(mem, patch(image="a:2"), metric="error_rate").id, approved_by="alice",
                           force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is False
    assert "error rate" in report.resolved_detail


def test_a_restart_alone_is_never_called_resolved():
    cluster, mem = broken(), FixMemory()
    cluster.why_broken = lambda pod: None
    state = {"stuck": True}
    cluster.why_broken = lambda pod: "CrashLoopBackOff" if state["stuck"] else None
    h = harness(cluster, mem)
    c = contract(mem, Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout", namespace="shop"))
    real_apply = h.executor.apply

    async def apply_and_heal(action, snap):
        result = await real_apply(action, snap)
        state["stuck"] = False
        return result

    async def snapshot(action):  # a restart's snapshot reads a client model, which this dict-based cluster is not
        return {"replicas": 2, "memory_limits": {}}

    h.executor.apply, h.executor.snapshot = apply_and_heal, snapshot
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is None
    assert "restart" in report.resolved_detail


def test_a_service_fix_is_checked_from_its_endpoints():
    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["selector"] = {"app": "chekout"}
    good = Action(kind=ActionKind.PATCH_SERVICE, target="checkout", namespace="shop",
                  service={"name": "checkout", "selector": {"app": "checkout"}})
    report = run(harness(cluster, mem).execute(contract(mem, good).id, approved_by="alice", force_before_after=True))
    assert report.resolved is True and "not tested on a copy" not in report.resolved_detail
    assert cluster.get("service", "checkout")["spec"]["selector"] == {"app": "checkout"}


def test_a_change_that_leaves_the_problem_is_undone_without_prometheus():
    cluster, mem = broken(), FixMemory()
    c = contract(mem, patch(env={"MODE": "x"}))
    report = run(harness(cluster, mem).execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome in (Outcome.REFUTED, Outcome.ABORTED)
    assert "env" not in cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]


def test_health_expectations_mean_healthy_whatever_was_asked_for():
    e = Expectation(metric="health", comparator=Comparator.DROP_PCT, value=1, within_seconds=300)
    assert (e.comparator, e.value) == (Comparator.LE, 0) and e.sustain_seconds >= 60


def test_the_plan_offers_health_when_there_is_nothing_else_to_measure():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    assert run(h._observable(ENTITY)) == ["health"]
    assert run(h._observable("svc:checkout")) == []


def test_the_report_and_the_person_read_it_the_same_way():
    from backend.harness.receipts import build, render_markdown
    from sniffdog.agent import in_words
    from sniffdog.guard_context import outcome_words

    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    c = contract(mem, patch(image="a:2"))
    run(h.execute(c.id, approved_by="alice"))
    attempt = mem.get_attempt(c.id)
    assert "**Resolved:** yes" in render_markdown(build(attempt, None))
    assert outcome_words("confirmed", attempt.contract.model_dump(mode="json"), resolved=True) == "resolved"
    assert in_words(attempt.contract.expectations[0].model_dump(mode="json")) == (
        "the workload is healthy in Kubernetes within 5 minutes")
    assert change_lines(attempt.contract.model_dump(mode="json"))


def test_a_removed_check_is_not_resolved_even_when_the_metric_improves():
    cluster, mem = broken(), FixMemory()
    container = cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]
    container["livenessProbe"] = {"tcpSocket": {"port": 8080}}

    class Better:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            now = cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]
            return (90.0 if "livenessProbe" in now else 10.0) if metric == "cpu_usage" else None

    h = harness(cluster, mem, metrics=Better())
    c = contract(mem, patch(image="a:2", probes={"liveness": None}), metric="cpu_usage")
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is None
    assert "removes the liveness check" in report.resolved_detail


def test_the_do_no_harm_checks_hold_during_a_health_copy_test():
    from backend.harness.contract import AbortCondition

    cluster, mem = broken(), FixMemory()

    class Harmful:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 90.0 if "-sdt" in entity else 10.0

    h = harness(cluster, mem, metrics=Harmful())
    c = contract(mem, patch(image="a:2"), source="agent")
    c.abort_if = [AbortCondition(metric="error_rate", comparator=Comparator.RISE_PCT, value=20)]
    mem.add_proposed(c := c.model_copy(update={"id": "fc_res0000002"}))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.ABORTED and "error rate 90.0% with the change, 10.0% without it" in report.detail


def test_a_healthy_service_change_that_was_not_tested_on_a_copy_is_not_called_proven():
    from backend.harness.collab import Workspace
    from backend.harness.referee import Referee

    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["selector"] = {"app": "chekout"}
    ref = Referee(harness(cluster, mem), workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    r = run(ref.submit(submission(service={"name": "checkout", "selector": {"app": "checkout"}}), agent))
    assert r["defaults"]["claim"]["metric"] == "health"
    view = run(ref.approve(r["submission_id"], "alice", changes_production=True))["verdict"]
    assert view["words"] == "resolved" and view["resolved"] is True
    assert "can't be tested on a copy" in view["sentence"] and "Proven" not in view["sentence"]
