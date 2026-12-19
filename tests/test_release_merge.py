"""Where safe writing meets the wider change types: a change of several parts, a quantity the server rewrites, an
object that can't be read."""

import copy

from backend.harness import Action, ActionKind, K8sDeploymentExecutor, Outcome
from backend.harness.executors import ActionResult

from .harness_helpers import contract
from .test_patch_release import CHANGES, Apps, _harness, applied, run


def test_a_later_part_refused_is_not_read_as_nothing_changed():
    """The first part reached the cluster and was undone, so neither wording for "nothing happened" may appear."""
    apps = Apps()
    h, mem, prediction = _harness(apps)
    scale, env = CHANGES["scale"], CHANGES["env"]
    c = contract(cid="fc_parts", within=60, sustain=10, abort=False).model_copy(update={
        "actions": [scale, env], "entity_id": "k8s/shop/web"})
    mem.record_incident(prediction(pid=c.incident_id, entity_name="web"))
    mem.add_proposed(c)
    real = h.executor.apply

    async def second_refused(action, snap):
        if action.kind is ActionKind.PATCH_CONTAINER:
            return ActionResult(False, "apply refused: container app changed after it was snapshotted; nothing was "
                                       "written", {"attempted": False})
        return await real(action, snap)

    h.executor.apply = second_refused
    assert run(h.execute(c.id, force_before_after=True)).status == "awaiting_approval"
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.FAILED_TO_APPLY, report.detail
    assert "nothing was written" not in report.detail and "nothing was changed" not in report.detail, report.detail
    assert report.rollbacks and apps.dep["spec"]["replicas"] == 2


def test_a_memory_limit_the_server_writes_its_own_way_is_still_this_change():
    apps = Apps()

    def rewrites(dep):
        limits = dep["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
        if limits["memory"] == "768Mi":
            limits["memory"] = "805306368e0"  # the same amount, in a form that can't be compared by reading it

    apps.normalize = rewrites
    change = CHANGES["memory limit"]
    apps, ex, snap = applied(change, apps)
    assert apps.dep["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] == "805306368e0"
    undone = run(ex.rollback(change, snap))
    assert undone.ok and apps.dep["spec"] == Apps().dep["spec"], undone.detail


def test_a_deployment_that_cannot_be_read_is_neither_written_nor_undone_over():
    change = CHANGES["image"]
    apps = Apps()
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    read, there = apps.read_namespaced_deployment, copy.deepcopy(apps.dep["spec"])

    def gone(name, ns):
        raise RuntimeError("password=hunter2-plant connection refused")

    apps.read_namespaced_deployment = gone
    done = run(ex.apply(change, snap))
    assert not done.ok and done.data.get("attempted") is False and "nothing was written" in done.detail, done.detail
    assert "hunter2-plant" not in done.detail and apps.dep["spec"] == there
    apps.read_namespaced_deployment = read
    assert run(ex.apply(change, snap)).ok
    written = copy.deepcopy(apps.dep["spec"])
    apps.read_namespaced_deployment = gone
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "by hand" in undone.detail and "hunter2-plant" not in undone.detail, undone.detail
    assert apps.dep["spec"] == written


def test_a_restart_is_not_held_to_what_was_read():
    change = Action(kind=ActionKind.RESTART_DEPLOYMENT, target="web", namespace="shop")
    apps = Apps()
    apps._write = lambda body, dry_run: copy.deepcopy(apps.dep)
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
