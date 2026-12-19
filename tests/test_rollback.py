"""Rolling a Deployment back to an earlier revision: pinned, dry-run, approved, tested on a copy, undone."""

import asyncio

import pytest
from pydantic import ValidationError

from backend.harness import Action, ActionKind, FixContract, FixMemory, K8sDeploymentExecutor
from backend.harness.contract import ContainerPatch
from backend.harness.executors import ARM_LABEL
from backend.harness.policy import AutonomyPolicy, Policy

from .kube_fakes import replica_set, shop


def run(coro):
    return asyncio.run(coro)


def executor(cluster):
    return K8sDeploymentExecutor(cluster.apps, cluster.core, cluster.networking, cluster.discovery, cluster.batch)


def action(**params):
    return Action(kind=ActionKind.ROLLBACK_DEPLOYMENT, target="checkout", namespace="shop", params=params)


def image(cluster, name="checkout"):
    return cluster.get("deployment", name)["spec"]["template"]["spec"]["containers"][0]["image"]


def test_a_revision_must_be_a_positive_number_and_stands_alone():
    for bad in ({"revision": 0}, {"revision": "2"}, {"revision": True}):
        with pytest.raises(ValidationError):
            action(**bad)
    with pytest.raises(ValidationError, match="on its own"):
        FixContract(hypothesis="bad rollout", expectations=[{"metric": "error_rate", "comparator": "drop_pct",
                    "value": 15, "within_seconds": 120}], actions=[action(), Action(
                        kind=ActionKind.PATCH_CONTAINER, target="checkout", namespace="shop",
                        container_patch=ContainerPatch(container="app", image="x:1"))])


def test_preparing_pins_the_previous_revision_and_says_what_it_changes():
    cluster = shop(env=[{"name": "API_KEY", "value": "hunter2"}])
    pinned = run(executor(cluster).prepare_action(action()))
    assert pinned.params == {"revision": 2, "from_revision": 3}
    assert "checkout:2.0 → checkout:1.9" in pinned.description
    assert "hunter2" not in pinned.description
    assert not cluster.writes


def test_a_named_revision_is_used():
    pinned = run(executor(shop()).prepare_action(action(revision=1)))
    assert pinned.params == {"revision": 1, "from_revision": 3}


@pytest.mark.parametrize("break_it,why", [
    (lambda c: [c.objects.pop(("replicaset", "shop", f"checkout-h{n}")) for n in (1, 2)], "no earlier revision"),
    (lambda c: c.forbidden.add("replicaset"), "cannot"),
    (lambda c: c.objects[("deployment", "shop", "checkout")]["spec"].update(paused=True), "paused"),
    (lambda c: c.objects[("deployment", "shop", "checkout")]["metadata"].pop("annotations"), "revision"),
])
def test_a_rollback_that_cannot_be_read_safely_is_refused(break_it, why):
    cluster = shop()
    break_it(cluster)
    with pytest.raises(Exception, match=why):
        run(executor(cluster).prepare_action(action()))
    assert not cluster.writes


@pytest.mark.parametrize("extra", [
    {"serviceAccountName": "admin"}, {"hostNetwork": True},
    {"volumes": [{"name": "root", "hostPath": {"path": "/"}}]},
    {"containers": [{"name": "app", "image": "shop/checkout:1.9", "securityContext": {"privileged": True}}]},
])
def test_an_old_revision_with_more_access_than_today_is_not_brought_back(extra):
    cluster = shop()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    cluster.add("replicaset", replica_set(dep, "2", image="shop/checkout:1.9", **extra))
    with pytest.raises(Exception, match="more access"):
        run(executor(cluster).prepare_action(action()))


def test_dry_run_apply_and_undo():
    cluster = shop()
    ex = executor(cluster)
    before = cluster.get("deployment", "checkout")["spec"]["template"]
    pinned = run(ex.prepare_action(action()))
    snap = run(ex.snapshot(pinned))
    assert run(ex.dry_run(pinned, snap)).ok and run(ex.dry_run_rollback(pinned, snap)).ok
    assert len(cluster.dry_runs) == 2 and not cluster.writes and image(cluster) == "shop/checkout:2.0"

    assert run(ex.apply(pinned, snap)).ok
    assert image(cluster) == "shop/checkout:1.9"
    assert "pod-template-hash" not in cluster.get("deployment", "checkout")["spec"]["template"]["metadata"]["labels"]
    assert run(ex.apply(pinned, snap)).ok  # running it again (after a crash) changes nothing more

    assert run(ex.rollback(pinned, snap)).ok
    assert cluster.get("deployment", "checkout")["spec"]["template"] == before


def test_nothing_is_applied_when_the_deployment_changed_after_the_snapshot():
    cluster = shop()
    ex = executor(cluster)
    pinned = run(ex.prepare_action(action()))
    snap = run(ex.snapshot(pinned))
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]["image"] = "hotfix:1"
    result = run(ex.apply(pinned, snap))
    assert not result.ok and "changed" in result.detail and image(cluster) == "hotfix:1"


def test_a_snapshot_refuses_when_the_deployment_moved_to_another_revision():
    cluster = shop()
    ex = executor(cluster)
    pinned = run(ex.prepare_action(action()))
    cluster.objects[("deployment", "shop", "checkout")]["metadata"]["annotations"][
        "deployment.kubernetes.io/revision"] = "4"
    with pytest.raises(Exception, match="since"):
        run(ex.snapshot(pinned))


def test_the_copy_under_test_runs_the_old_revision_and_the_other_the_current_one():
    cluster = shop()
    ex = executor(cluster)
    pinned = run(ex.prepare_action(action()))
    c = FixContract(id="fc_back000001", hypothesis="the new image broke it", actions=[pinned], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    from backend.harness.causal import TWO_ARM, choose_design

    assert choose_design(c) == TWO_ARM
    snaps = {"0": run(ex.snapshot(pinned))}
    assert run(ex.dry_run_arms(c, snaps, TWO_ARM, replicas=1)).ok
    arms = run(ex.create_arms(c, snaps, TWO_ARM, replicas=1))
    treatment = cluster.get("deployment", arms["treatment"]["name"])
    baseline = cluster.get("deployment", arms["control"]["name"])
    assert treatment["spec"]["template"]["spec"]["containers"][0]["image"] == "shop/checkout:1.9"
    assert baseline["spec"]["template"]["spec"]["containers"][0]["image"] == "shop/checkout:2.0"
    for arm, role in ((treatment, "treatment"), (baseline, "baseline")):
        assert arm["spec"]["template"]["metadata"]["labels"][ARM_LABEL] == role
        assert arm["spec"]["template"]["metadata"]["labels"]["app"] == "checkout"
    assert image(cluster) == "shop/checkout:2.0"


def test_an_old_revision_that_could_not_be_copied_safely_is_not_copied():
    cluster = shop()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    cluster.add("replicaset", replica_set(dep, "2", volumes=[{"name": "d", "persistentVolumeClaim": {"claimName": "pg"}}]))
    ex = executor(cluster)
    pinned = run(ex.prepare_action(action()))
    c = FixContract(id="fc_back000002", hypothesis="the new image broke it", actions=[pinned], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    result = run(ex.dry_run_arms(c, {"0": run(ex.snapshot(pinned))}, "two_arm", replicas=1))
    assert not result.ok and "pg" in result.detail


def test_protected_namespaces_stay_protected():
    c = FixContract(hypothesis="roll it back", actions=[Action(
        kind=ActionKind.ROLLBACK_DEPLOYMENT, target="coredns", namespace="kube-system")], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    assert "namespace 'kube-system' is protected" in Policy().violations(c)


class Errors:
    """error_rate: low on whatever runs the previous version (the copy under test, or the deployment itself)."""

    def __init__(self, cluster):
        self.cluster = cluster

    def list_metrics(self, entity):
        return ["error_rate"]

    async def read(self, entity, metric):
        fixed = "-sdt" in entity or ("-sdb" not in entity and image(self.cluster) == "shop/checkout:1.9")
        return 2.0 if fixed else 40.0


def rollback_contract(mem, *, source="runbook", cid="fc_back000003"):
    from .harness_helpers import prediction

    c = FixContract(id=cid, incident_id="p1", entity_id="k8s/shop/checkout", hypothesis="the new image broke it",
                    source=source, risk="low", actions=[action(revision=2, from_revision=3)], expectations=[
                        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 300}])
    mem.record_incident(prediction(entity_name="checkout", failure="crash", entity_id="k8s/shop/checkout"))
    mem.add_proposed(c)
    return c


def harness(cluster, mem, **kw):
    from backend.harness import FixHarness
    from backend.harness.causal import CausalConfig

    from .harness_helpers import FakeClock

    clock = FakeClock()
    return FixHarness(mem, [], kw.pop("metrics", Errors(cluster)), executor(cluster), poll_interval=5.0, clock=clock.now,
                      sleep=clock.sleep, causal=CausalConfig(batch_seconds=20, warmup_seconds=10), **kw)


def test_a_rollback_is_never_approved_automatically():
    from backend.harness.memory import ClassStats

    cluster, mem = shop(), FixMemory()
    mem.class_stats = lambda fix_class: ClassStats(fix_class, 20, 20, 0, 0.99)
    h = harness(cluster, mem, autonomy=AutonomyPolicy(max_level="canary_auto"))
    report = run(h.execute(rollback_contract(mem).id))
    assert report.status == "awaiting_approval"
    assert not cluster.writes


def test_an_approved_rollback_is_tested_on_a_copy_then_applied():
    cluster, mem = shop(), FixMemory()
    h = harness(cluster, mem)
    report = run(h.execute(rollback_contract(mem).id, approved_by="alice"))
    assert report.evidence.value == "causal"
    assert report.outcome.value == "confirmed" and image(cluster) == "shop/checkout:1.9"
    # the copies are gone either way
    assert not [k for k in cluster.objects if "-sdt" in k[2] or "-sdb" in k[2]]


def test_a_proven_rollback_from_another_agent_leaves_production_alone():
    cluster, mem = shop(), FixMemory()
    h = harness(cluster, mem)
    report = run(h.execute(rollback_contract(mem, source="agent").id, approved_by="alice"))
    assert report.outcome.value == "confirmed" and image(cluster) == "shop/checkout:2.0"


def test_a_rollback_that_does_not_help_in_production_is_undone():
    cluster, mem = shop(), FixMemory()

    class OnlyTheCopy(Errors):
        async def read(self, entity, metric):
            return 2.0 if "-sdt" in entity else 40.0

    h = harness(cluster, mem, metrics=OnlyTheCopy(cluster))
    report = run(h.execute(rollback_contract(mem).id, approved_by="alice"))
    assert report.outcome.value in ("refuted", "aborted") and image(cluster) == "shop/checkout:2.0"
    assert any("back to revision 3" in r for r in report.rollbacks)


# ── every way in: an agent's submission, the approval a person reads, the history ──

def referee(cluster=None, **kw):
    from backend.harness.collab import Workspace
    from backend.harness.referee import Referee

    cluster, mem = cluster or shop(), FixMemory()
    h = harness(cluster, mem, **kw)
    ws = Workspace(mem)
    agent, _ = ws.create_agent("bits")
    return Referee(h, workspace=ws), agent, cluster


def submission(**kw):
    from backend.harness.referee import Submission

    return Submission(workload={"namespace": "shop", "deployment": "checkout"}, **kw)


def test_a_submission_needs_something_to_change():
    with pytest.raises(ValidationError, match="nothing to change"):
        submission()


def test_an_agent_can_ask_for_a_rollback_and_the_person_sees_which_revision():
    from backend.harness.wording import change_lines

    ref, agent, cluster = referee()
    r = run(ref.submit(submission(rollback=True), agent))
    assert r["status"] == "awaiting_approval" and r["verification"] == "causal" and not cluster.writes
    contract = ref.harness.memory.get_attempt(r["contract_id"]).contract
    line, *fields = change_lines(contract.model_dump(mode="json"))
    assert "roll shop/checkout back to revision 2 (now 3)" in line and "checkout:2.0 → checkout:1.9" in line
    assert fields == ['    containers[app].image: "shop/checkout:2.0" -> "shop/checkout:1.9"']  # every field written


def test_a_rollback_with_nowhere_to_go_is_refused_at_submission():
    from backend.harness.referee import Refused

    cluster = shop()
    cluster.forbidden.add("replicaset")
    ref, agent, _ = referee(cluster)
    with pytest.raises(Refused, match="revision history"):
        run(ref.submit(submission(rollback=True), agent))


def test_a_rollback_is_in_the_history_under_its_own_key():
    from backend.harness.collab import change_keys
    from sniffdog.guard_context import change_words
    from sniffdog.mcp import submitted_keys

    ref, agent, _ = referee()
    r = run(ref.submit(submission(rollback={"revision": 1}), agent))
    contract = ref.harness.memory.get_attempt(r["contract_id"]).contract
    assert change_keys(contract) == ["deployment:rollback"] == submitted_keys([], rollback=True)
    assert "roll back to revision 1" in change_words(contract.model_dump(mode="json"))


def test_a_remembered_rollback_picks_its_revision_again_where_it_is_replayed():
    from backend.harness.memory import RecalledFix
    from backend.harness.proposers import MemoryProposer, ProposalContext

    old = FixContract(hypothesis="the new image broke it", actions=[action(revision=7, from_revision=8)],
                      expectations=[{"metric": "error_rate", "comparator": "drop_pct", "value": 15,
                                     "within_seconds": 120}])
    ctx = ProposalContext(prediction={}, signature=None, recalled=[RecalledFix(
        "crash:rollback_deployment", 1, 1, 0, 0, 0, 0.5, 1.0, 0.0, exemplar=old)], incident_id="p2",
        entity_id="k8s/shop/checkout", namespace="shop", deployment="checkout", observable_metrics=None,
        memory=FixMemory())
    (proposal,) = run(MemoryProposer().propose(ctx))
    assert proposal.contract.actions[0].params == {}


def test_the_plan_pins_a_proposed_rollback_or_says_why_it_cannot_be_done():
    from backend.harness.proposers import Proposal

    from .harness_helpers import prediction

    class Proposes:
        name = "test"

        async def propose(self, ctx):
            return [Proposal(FixContract(incident_id=ctx.incident_id, entity_id=ctx.entity_id,
                                         hypothesis="the new image broke it", actions=[action()], expectations=[
                                             {"metric": "error_rate", "comparator": "drop_pct", "value": 15,
                                              "within_seconds": 120}]), 0.5)]

    for broken in (False, True):
        cluster, mem = shop(), FixMemory()
        if broken:
            cluster.forbidden.add("replicaset")
        h = harness(cluster, mem)
        h.proposers = [Proposes()]
        plan = run(h.plan(prediction(entity_name="checkout", failure="crash", entity_id="k8s/shop/checkout")
                          | {"namespace": "shop"}))
        if broken:
            assert not plan.proposals and "revision history" in plan.blocked[0]["reasons"][0]
        else:
            assert plan.proposals[0].contract.actions[0].params == {"revision": 2, "from_revision": 3}


def test_git_is_never_silently_left_behind():
    """A workload Git owns: a change Sniffdog cannot write into Git is not applied over Git's head."""
    from types import SimpleNamespace

    from backend.harness.gitops import GitOpsHook

    hook = GitOpsHook.__new__(GitOpsHook)
    hook.config = SimpleNamespace(source_for=lambda ns, dep: object())
    hook.argo = None
    c = FixContract(hypothesis="roll it back", actions=[action(revision=2, from_revision=3)], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    reason = run(hook.before_apply(c))
    assert reason and "Git" in reason
