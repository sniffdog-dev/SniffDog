"""A cluster check whose finding shows what the repair is hands over that fix, typed. No model writes it, and it goes
through the same approval and undo as any other."""

import asyncio
import json

import pytest

from backend.harness import FixMemory, Outcome
from backend.harness.checks import run as run_checks
from backend.harness.checks.base import Snapshot
from backend.harness.collab import Workspace
from backend.harness.proposers import RuleProposer
from backend.harness.referee import Referee, Submission

from .harness_helpers import prediction
from .kube_fakes import Cluster, deployment, shop
from .test_resolved import harness

NOW = 2_000_000_000.0
OLD = "2033-05-17T00:00:00Z"  # long before NOW


def run(coro):
    return asyncio.run(coro)


def _service(selector=None, target=8080, name="checkout"):
    return {"metadata": {"name": name, "namespace": "shop", "creationTimestamp": OLD},
            "spec": {"selector": selector or {"app": "checkout"}, "ports": [{"port": 80, "targetPort": target}]}}


def _pod(dep):
    template = dep["spec"]["template"]
    return {"metadata": {"name": f"{dep['metadata']['name']}-1", "namespace": "shop", "creationTimestamp": OLD,
                         "labels": dict(template["metadata"]["labels"])},
            "spec": {"containers": template["spec"]["containers"]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True",
                                                           "lastTransitionTime": OLD}]}}


def findings(*deployments, services, pods=None):
    for d in deployments:
        d["metadata"]["creationTimestamp"] = OLD
    objects = {"services": services, "deployments": list(deployments),
               "pods": [_pod(d) for d in deployments] if pods is None else pods,
               "statefulsets": [], "daemonsets": [], "replicasets": [], "jobs": [], "cronjobs": []}
    return run_checks(Snapshot(objects=objects, now=NOW), only={"network"}).findings


def fix_of(found, check):
    return next((f.fix for f in found if f.check == check), None)


def test_a_typo_in_a_selector_comes_with_its_correction():
    found = findings(deployment(), services=[_service({"app": "chekout"})])
    assert fix_of(found, "service_selects_no_pods") == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "service": {"name": "checkout", "selector": {"app": "checkout"}}}


@pytest.mark.parametrize("selector,labels", [
    ({"app": "billing"}, {"app": "checkout"}),  # not a typo
    ({"app": "checkout", "version": "v2"}, {"app": "checkout", "version": "v1"}),  # a release switch
    ({"app": "checkout-v2"}, {"app": "checkout-v1"}),  # only a number differs
    ({"app": "chekout", "tier": "wbe"}, {"app": "checkout", "tier": "web"}),  # two things differ
    ({"app": "db"}, {"app": "de"}),  # too short to call a typo
])
def test_a_selector_that_might_be_meant_is_left_to_a_person(selector, labels):
    found = findings(deployment(labels=labels), services=[_service(selector)])
    assert fix_of(found, "service_selects_no_pods") is None


def test_a_service_named_for_nothing_gets_no_fix():
    found = findings(deployment(), services=[_service({"app": "chekout"}, name="front")])
    assert fix_of(found, "service_selects_no_pods") is None


def test_a_port_name_nobody_declares_points_at_the_only_port_there_is():
    found = findings(deployment(), services=[_service(target="web")])
    assert fix_of(found, "service_target_port_unmatched") == {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "service": {"name": "checkout", "ports": [{"port": 80, "target_port": 8080}]}}


def test_two_declared_ports_are_a_choice_not_a_proof():
    dep = deployment()
    dep["spec"]["template"]["spec"]["containers"][0]["ports"] = [{"containerPort": 8080}, {"containerPort": 9000}]
    assert fix_of(findings(dep, services=[_service(target="web")]), "service_target_port_unmatched") is None


def test_a_numeric_port_guess_is_not_offered_as_a_fix():
    assert fix_of(findings(deployment(), services=[_service(target=9999)]), "service_target_port_unmatched") is None


def _stuck(reason="ImagePullBackOff", old_ready=2):
    dep = deployment()
    dep["metadata"].update(creationTimestamp=OLD, generation=1)
    dep["status"] = {"observedGeneration": 1, "replicas": 3, "readyReplicas": old_ready,
                     "availableReplicas": old_ready, "conditions": [{
                         "type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded",
                         "message": "timed out", "lastTransitionTime": OLD, "lastUpdateTime": OLD}]}

    def rs(name, revision, ready):
        return {"metadata": {"name": name, "namespace": "shop", "creationTimestamp": OLD,
                             "annotations": {"deployment.kubernetes.io/revision": revision},
                             "ownerReferences": [{"kind": "Deployment", "name": "checkout",
                                                  "uid": dep["metadata"].get("uid")}]},
                "spec": {"replicas": 2, "template": dep["spec"]["template"]},
                "status": {"replicas": 2, "readyReplicas": ready, "availableReplicas": ready}}

    pod = _pod(dep)
    pod["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": "checkout-new"}]
    pod["status"] = {"phase": "Pending", "conditions": [{"type": "Ready", "status": "False"}], "containerStatuses": [
        {"name": "app", "ready": False, "restartCount": 0, "state": {"waiting": {"reason": reason}}}]}
    objects = {"deployments": [dep], "pods": [pod], "events": [],
               "replicasets": [rs("checkout-new", "3", 0), rs("checkout-old", "2", old_ready)]}
    return run_checks(Snapshot(objects=objects, now=NOW), only={"rollouts"}).findings


def test_a_stuck_rollout_whose_old_version_still_serves_comes_with_the_rollback():
    fix = fix_of(_stuck(), "deployment_rollout_stuck")
    assert fix == {"workload": {"namespace": "shop", "deployment": "checkout"}, "rollback": {}}


def test_a_first_rollout_has_nothing_to_go_back_to():
    assert fix_of(_stuck(old_ready=0), "deployment_rollout_stuck") is None


def test_every_ready_fix_is_one_the_referee_takes():
    for found in (findings(deployment(), services=[_service({"app": "chekout"})]),
                  findings(deployment(), services=[_service(target="web")]), _stuck()):
        for f in found:
            if f.fix:
                Submission.model_validate(f.fix)
                assert f.to_dict()["fix"] == f.fix
    assert all("fix" not in f.to_dict() for f in _stuck(old_ready=0))


def typo_cluster():
    cluster = shop()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["selector"] = {"app": "chekout"}
    cluster.objects[("service", "shop", "checkout")]["metadata"]["creationTimestamp"] = "2020-01-01T00:00:00Z"
    return cluster


def test_the_plan_offers_the_ready_fix_without_any_model():
    cluster, mem = typo_cluster(), FixMemory()
    h = harness(cluster, mem)
    h.proposers = [RuleProposer(h.executor)]
    incident = prediction(entity_name="checkout", failure="crash", entity_id="k8s/shop/checkout") | {
        "namespace": "shop", "root_cause_attribution": []}
    plan = run(h.plan(incident))
    (proposal,) = plan.proposals
    c = proposal.contract
    assert c.source == "rule" and c.actions[0].kind.value == "patch_service"
    assert c.expectations[0].metric == "health" and "chekout" in c.actions[0].description

    held = run(h.execute(c.id))  # the same approval as any other change
    assert held.status == "awaiting_approval" and not cluster.writes
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is True, (report.detail, report.resolved_detail)
    assert cluster.get("service", "checkout")["spec"]["selector"] == {"app": "checkout"}


def test_the_plan_offers_nothing_for_another_workload_or_an_unreadable_cluster():
    for arrange in (lambda c: None, lambda c: c.forbidden.add("service")):
        cluster = typo_cluster()
        arrange(cluster)
        dep = "billing" if not cluster.forbidden else "checkout"
        if dep == "billing":
            cluster.add("deployment", deployment("billing", labels={"app": "billing"}))
        h = harness(cluster, FixMemory())
        h.proposers = [RuleProposer(h.executor)]
        plan = run(h.plan(prediction(entity_name=dep, entity_id=f"k8s/shop/{dep}") | {"namespace": "shop"}))
        assert not plan.proposals


def test_a_ready_fix_submitted_as_it_is_waits_for_a_person():
    cluster, mem = typo_cluster(), FixMemory()
    ref = Referee(harness(cluster, mem), workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    found = findings(deployment(), services=[_service({"app": "chekout"})])
    r = run(ref.submit(Submission.model_validate(found[0].fix), agent))
    assert r["status"] == "awaiting_approval" and not cluster.writes


def test_the_person_and_the_agent_see_that_a_fix_is_ready():
    from rich.console import Console

    from sniffdog import checkup, look

    report = {"findings": [f.to_dict() for f in findings(deployment(), services=[_service({"app": "chekout"})])],
              "checked": {"network": 1}, "not_checked": []}
    assert '"fix"' in json.dumps(look.cluster_report(report))
    console = Console(width=200, record=True)
    checkup.render(console, report)
    assert "ready fix" in console.export_text()


def test_every_local_harness_has_the_rule_proposer(monkeypatch):
    from backend.harness.local import build_local_harness

    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "simulated")
    names = [p.name for p in build_local_harness(FixMemory()).proposers]
    assert "rule" in names and names.index("rule") < len(names)
    assert Cluster  # the fake cluster the other tests use
