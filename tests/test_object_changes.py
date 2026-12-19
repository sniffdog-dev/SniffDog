"""Changes to a Service, ConfigMap, NetworkPolicy and ResourceQuota: dry run, snapshot, approval, apply, undo.

None of them can be tried on a copy, so none is ever called proven."""

import asyncio
import copy

import pytest
from pydantic import ValidationError

from backend.harness import Action, ActionKind, FixContract, FixMemory, Outcome
from backend.harness.contract import ConfigMapPatch, NetworkPolicyPatch, QuotaPatch, ServicePatch
from backend.harness.masking import MARK
from backend.harness.policy import Policy
from backend.harness.wording import change_lines

from .kube_fakes import deployment, shop
from .test_rollback import executor, harness, referee, submission


def run(coro):
    return asyncio.run(coro)


def cluster_with_objects(**dep):
    cluster = shop(**dep)
    d = cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]
    d["containers"][0]["envFrom"] = [{"configMapRef": {"name": "checkout-config"}}]
    cluster.objects[("service", "shop", "checkout")]["spec"]["selector"] = {"app": "chekout"}
    cluster.add("configmap", {"metadata": {"name": "checkout-config"},
                              "data": {"POOL_SIZE": "1", "app.yaml": "mode: fast\n"}})
    cluster.add("networkpolicy", {"metadata": {"name": "checkout-in"}, "spec": {
        "podSelector": {"matchLabels": {"app": "checkout"}}, "policyTypes": ["Ingress"],
        "ingress": [{"from": [{"podSelector": {"matchLabels": {"app": "nobody"}}}]}]}})
    cluster.add("resourcequota", {"metadata": {"name": "compute"},
                                  "spec": {"hard": {"pods": "2", "limits.memory": "1Gi"}}})
    return cluster


def service(**fields):
    return Action(kind=ActionKind.PATCH_SERVICE, target="checkout", namespace="shop",
                  service=ServicePatch(**{"name": "checkout", **fields}))


def configmap(**fields):
    return Action(kind=ActionKind.PATCH_CONFIGMAP, target="checkout", namespace="shop",
                  configmap=ConfigMapPatch(**{"name": "checkout-config", **fields}))


def netpol(**fields):
    return Action(kind=ActionKind.PATCH_NETWORKPOLICY, target="checkout", namespace="shop",
                  network_policy=NetworkPolicyPatch(**{"name": "checkout-in", **fields}))


def quota(**fields):
    return Action(kind=ActionKind.PATCH_QUOTA, target="checkout", namespace="shop",
                  quota=QuotaPatch(**{"name": "compute", **fields}))


ALLOW_WEB = [{"from": [{"podSelector": {"matchLabels": {"app": "web"}}}], "ports": [{"port": 8080}]}]
CHANGES = {
    "service": service(selector={"app": "checkout"}, ports=[{"port": 80, "target_port": 8080}]),
    "configmap": configmap(data={"POOL_SIZE": "20", "NEW": "x"}),
    "networkpolicy": netpol(ingress=ALLOW_WEB),
    "resourcequota": quota(hard={"pods": "4"}),
}
NAMES = {"service": "checkout", "configmap": "checkout-config", "networkpolicy": "checkout-in",
         "resourcequota": "compute"}


def state(cluster, kind):
    obj = cluster.get(kind, NAMES[kind])
    return obj.get("data") if kind == "configmap" else obj["spec"]


def ready_change(cluster, action):
    ex = executor(cluster)
    prepared = run(ex.prepare_action(action))
    return ex, prepared, run(ex.snapshot(prepared))


def test_the_typed_patches_are_validated():
    for bad in (lambda: ServicePatch(name="s"), lambda: ServicePatch(name="s", selector={}),
                lambda: ServicePatch(name="s", type="LoadBalancer"),
                lambda: ServicePatch(name="s", ports=[{"port": 80, "target_port": 80, "node_port": 30000}]),
                lambda: ConfigMapPatch(name="c"), lambda: NetworkPolicyPatch(name="p"),
                lambda: NetworkPolicyPatch(name="p", pod_selector={}),
                lambda: QuotaPatch(name="q", hard={}), lambda: QuotaPatch(name="q", hard={"pods": "many"})):
        with pytest.raises(ValidationError):
            bad()
    # the Kubernetes spelling is understood, as an agent reads it
    rule = NetworkPolicyPatch(name="p", ingress=[{"from": [{"ipBlock": {"cidr": "10.0.0.0/8"}}]}])
    assert rule.spec_values() == {"ingress": [{"from": [{"ipBlock": {"cidr": "10.0.0.0/8"}}]}]}
    with pytest.raises(ValidationError):
        Action(kind=ActionKind.PATCH_SERVICE, target="checkout")


@pytest.mark.parametrize("kind", list(CHANGES))
def test_dry_run_apply_and_undo(kind):
    cluster = cluster_with_objects()
    before = state(cluster, kind)
    ex, action, snap = ready_change(cluster, CHANGES[kind])
    assert run(ex.dry_run(action, snap)).ok and run(ex.dry_run_rollback(action, snap)).ok
    assert not cluster.writes and state(cluster, kind) == before

    applied = run(ex.apply(action, snap))
    assert applied.ok, applied.detail
    assert state(cluster, kind) != before
    undone = run(ex.rollback(action, snap))
    assert undone.ok, undone.detail
    assert state(cluster, kind) == before


def test_what_each_change_writes():
    cluster = cluster_with_objects()
    for action in CHANGES.values():
        ex, a, snap = ready_change(cluster, action)
        assert run(ex.apply(a, snap)).ok
    assert state(cluster, "service") == {"selector": {"app": "checkout"}, "ports": [{"port": 80, "targetPort": 8080}]}
    assert state(cluster, "configmap")["POOL_SIZE"] == "20" and state(cluster, "configmap")["app.yaml"] == "mode: fast\n"
    assert state(cluster, "networkpolicy")["ingress"] == ALLOW_WEB
    assert state(cluster, "resourcequota")["hard"] == {"pods": "4", "limits.memory": "1Gi"}


def test_a_config_map_read_as_settings_restarts_the_pods_both_ways():
    cluster = cluster_with_objects()
    ex, action, snap = ready_change(cluster, configmap(data={"POOL_SIZE": "20"}))
    assert action.configmap.restart is True
    restarted = lambda: cluster.get("deployment", "checkout")["spec"]["template"]["metadata"].get("annotations")  # noqa
    assert run(ex.apply(action, snap)).ok
    first = restarted()
    assert first
    assert run(ex.rollback(action, snap)).ok
    assert restarted() != first and state(cluster, "configmap")["POOL_SIZE"] == "1"


def test_a_config_map_only_mounted_is_not_restarted_for():
    cluster = cluster_with_objects()
    pod = cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]
    pod["containers"][0].pop("envFrom")
    pod["volumes"] = [{"name": "c", "configMap": {"name": "checkout-config"}}]
    assert run(executor(cluster).prepare_action(configmap(data={"POOL_SIZE": "2"}))).configmap.restart is False


def _other(cluster, **pod):
    other = cluster.add("deployment", deployment("billing", labels={"app": "billing"}))
    other["spec"]["template"]["spec"].update(pod)
    return other


@pytest.mark.parametrize("action,arrange,why", [
    (CHANGES["configmap"], lambda c: _other(c, volumes=[{"name": "c", "configMap": {"name": "checkout-config"}}]),
     "billing also reads"),
    (CHANGES["configmap"], lambda c: c.objects[("configmap", "shop", "checkout-config")].update(immutable=True),
     "immutable"),
    (configmap(name="other-config", data={"A": "1"}),
     lambda c: c.add("configmap", {"metadata": {"name": "other-config"}, "data": {}}), "does not read"),
    (service(selector={"app": "billing"}), _other, "would no longer serve"),
    (service(selector={"tier": "web"}), lambda c: [
        _other(c)["spec"]["template"]["metadata"]["labels"].update(tier="web"),
        c.objects[("deployment", "shop", "checkout")]["spec"]["template"]["metadata"]["labels"].update(tier="web")],
     "billing"),
    (service(ports=[{"port": 80, "target_port": 9000}]), lambda c: None, "not this workload"),
    (service(selector={"app": "checkout"}, ports=[{"port": 443, "target_port": 8080}]), lambda c: None, "no port 443"),
    (service(selector={"app": "checkout"}, ports=[{"port": 80, "target_port": "web"}]), lambda c: None, "port named"),
    (CHANGES["networkpolicy"], lambda c: c.objects[("networkpolicy", "shop", "checkout-in")]["spec"].update(
        podSelector={}) or _other(c), "billing"),
    (netpol(egress=[]), lambda c: None, "Egress"),
    (quota(hard={"pods": "1"}), lambda c: None, "only raised"),
    (quota(hard={"pods": "5"}), lambda c: None, "more than double"),
    (quota(hard={"services": "9"}), lambda c: None, "no limit on services"),
    (CHANGES["resourcequota"], lambda c: c.forbidden.add("resourcequota"), "cannot read"),
    (CHANGES["configmap"], lambda c: c.forbidden.add("statefulset"), "cannot tell"),
    (CHANGES["service"], lambda c: c.forbidden.add("pod"), "cannot tell"),
])
def test_what_would_reach_further_than_the_workload_is_refused(action, arrange, why):
    cluster = cluster_with_objects()
    arrange(cluster)
    with pytest.raises(Exception, match=why):
        run(executor(cluster).prepare_action(action))
    assert not cluster.writes


@pytest.mark.parametrize("action,why", [
    (configmap(data={"db_password": "x"}), "secret"),
    (configmap(data={"app.yaml": f"password: {MARK}\n"}), "REDACTED"),
    (configmap(data={"URL": "postgres://app:hunter2@db/shop"}), "credential"),
])
def test_secrets_are_not_written_into_config_maps(action, why):
    c = FixContract(hypothesis="settings are wrong", actions=[action], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    assert any(why in v for v in Policy().violations(c)), Policy().violations(c)


def test_there_is_no_way_to_name_a_secret_rbac_webhook_or_namespace():
    assert not [k for k in ActionKind if any(w in k.value for w in ("secret", "role", "webhook", "namespace", "delete"))]
    c = FixContract(hypothesis="dns is wrong", actions=[Action(
        kind=ActionKind.PATCH_CONFIGMAP, target="coredns", namespace="kube-system",
        configmap=ConfigMapPatch(name="coredns", data={"Corefile": "."}))], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    assert "namespace 'kube-system' is protected" in Policy().violations(c)


@pytest.mark.parametrize("kind", list(CHANGES))
def test_neither_the_change_nor_its_undo_writes_over_somebody_elses_change(kind):
    cluster = cluster_with_objects()
    ex, action, snap = ready_change(cluster, CHANGES[kind])
    theirs = {"service": {"spec": {"selector": {"app": "theirs"}}}, "configmap": {"data": {"POOL_SIZE": "99"}},
              "networkpolicy": {"spec": {"ingress": [{}]}}, "resourcequota": {"spec": {"hard": {"pods": "77"}}}}[kind]
    cluster.patch(kind, NAMES[kind], "shop", theirs)
    cluster.writes.clear()
    now = state(cluster, kind)

    applied = run(ex.apply(action, snap))
    assert not applied.ok and "changed" in applied.detail
    undone = run(ex.rollback(action, snap))  # what the harness does after a failed apply
    assert not cluster.writes and state(cluster, kind) == now
    assert not undone.ok and "left as it is" in undone.detail


def test_undoing_what_was_never_applied_writes_nothing():
    cluster = cluster_with_objects()
    for action in CHANGES.values():
        ex, a, snap = ready_change(cluster, action)
        assert run(ex.rollback(a, snap)).ok
    assert not cluster.writes


def test_values_the_server_fills_in_do_not_stop_the_undo():
    cluster = cluster_with_objects()
    ex, action, snap = ready_change(cluster, netpol(ingress=ALLOW_WEB))
    assert run(ex.apply(action, snap)).ok
    cluster.objects[("networkpolicy", "shop", "checkout-in")]["spec"]["ingress"][0]["ports"][0]["protocol"] = "TCP"
    ex2, q, qsnap = ready_change(cluster, quota(hard={"limits.memory": "2048Mi"}))
    assert run(ex2.apply(q, qsnap)).ok
    cluster.objects[("resourcequota", "shop", "compute")]["spec"]["hard"]["limits.memory"] = "2Gi"
    assert run(ex.rollback(action, snap)).ok and run(ex2.rollback(q, qsnap)).ok
    assert state(cluster, "resourcequota")["hard"]["limits.memory"] == "1Gi"


def test_the_person_sees_the_exact_change():
    cluster = cluster_with_objects()
    ex = executor(cluster)
    actions = [run(ex.prepare_action(a)) for a in (*CHANGES.values(), netpol(ingress=[{}]))]
    said = "\n".join("\n".join(change_lines({"actions": [a.model_dump(mode="json")]})) for a in actions)
    for wanted in ("app=checkout", "port 80 sends to 8080", "POOL_SIZE=20", "restarts shop/checkout", "app: web",
                   "pods 4", "every workload in shop", "replaces", "chekout", "all incoming traffic"):
        assert wanted.replace("app: web", '"app": "web"') in said, (wanted, said)


def test_a_change_that_is_approved_and_does_not_help_is_undone_and_never_proven():
    cluster = cluster_with_objects()
    ref, agent, cluster = referee(cluster)
    before = copy.deepcopy(state(cluster, "service"))
    r = run(ref.submit(submission(service={"name": "checkout", "selector": {"app": "checkout"}}), agent))
    assert r["status"] == "awaiting_approval" and r["tested_on_copy"] is False and not cluster.writes
    out = run(ref.approve(r["submission_id"], "alice", changes_production=True))
    assert out["outcome"] in ("refuted", "aborted") and state(cluster, "service") == before
    assert out["verdict"]["sentence"].startswith("Not improved")


def test_a_change_that_helps_is_kept_and_called_improved():
    cluster = cluster_with_objects()

    class Metrics:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 1.0 if state(cluster, "service")["selector"] == {"app": "checkout"} else 100.0

    ref, agent, cluster = referee(cluster, metrics=Metrics())
    r = run(ref.submit(submission(service={"name": "checkout", "selector": {"app": "checkout"}}), agent))
    out = run(ref.approve(r["submission_id"], "alice", changes_production=True))
    assert out["outcome"] == "confirmed" and state(cluster, "service")["selector"] == {"app": "checkout"}
    assert out["verdict"]["words"] == "improved" and "not proof" in out["verdict"]["sentence"]
    receipt = ref.harness.memory.get_attempt(r["contract_id"])
    assert receipt.evidence.value == "canary"


def test_a_change_refused_at_apply_time_is_not_undone_over_the_other_change():
    """The whole path: approved, somebody changes the object, apply refuses, the automatic undo stays away."""
    from .harness_helpers import prediction

    cluster = cluster_with_objects()

    class Metrics:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 40.0

    mem = FixMemory()
    h = harness(cluster, mem, metrics=Metrics())
    c = FixContract(id="fc_obj000001", incident_id="p1", entity_id="k8s/shop/checkout", hypothesis="selector typo",
                    actions=[service(selector={"app": "checkout"})], expectations=[
                        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    mem.record_incident(prediction(entity_name="checkout", entity_id="k8s/shop/checkout"))
    mem.add_proposed(c)
    assert run(h.execute(c.id)).status == "awaiting_approval"
    cluster.patch("service", "checkout", "shop", {"spec": {"selector": {"app": "theirs"}}})
    cluster.writes.clear()
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.FAILED_TO_APPLY
    assert state(cluster, "service")["selector"]["app"] == "theirs" and not cluster.writes


def test_a_remembered_object_change_is_not_replayed_on_another_workload():
    from backend.harness.memory import RecalledFix
    from backend.harness.proposers import MemoryProposer, ProposalContext

    old = FixContract(hypothesis="selector typo", actions=[service(selector={"app": "checkout"})], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    recalled = RecalledFix("x:patch_service", 1, 1, 0, 0, 0, 0.5, 1.0, 0.0, exemplar=old)
    for dep, expected in (("billing", 0), ("checkout", 1)):
        ctx = ProposalContext(prediction={}, signature=None, recalled=[recalled], incident_id="p2",
                              entity_id=f"k8s/shop/{dep}", namespace="shop", deployment=dep, observable_metrics=None,
                              memory=FixMemory())
        assert len(run(MemoryProposer().propose(ctx))) == expected


def test_history_keys_and_words():
    from backend.harness.collab import change_keys
    from sniffdog.guard_context import change_words, outcome_words
    from sniffdog.mcp import submitted_keys

    c = FixContract(hypothesis="settings are wrong", actions=[CHANGES["service"], CHANGES["configmap"]], expectations=[
        {"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 120}])
    keys = change_keys(c)
    assert "service:checkout:selector" in keys and "configmap:checkout-config:POOL_SIZE" in keys
    assert keys == submitted_keys([], service={"name": "checkout", "selector": {"app": "checkout"},
                                               "ports": [{"port": 80}]},
                                  configmap={"name": "checkout-config", "data": {"POOL_SIZE": "20", "NEW": "x"}})
    dumped = c.model_dump(mode="json")
    assert "service checkout" in change_words(dumped) and "configmap checkout-config" in change_words(dumped)
    assert outcome_words("confirmed", dumped) == "improved, not tested on a copy"
