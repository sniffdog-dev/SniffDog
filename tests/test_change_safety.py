"""The edges of the wider changes: what a person reads, what an undo may write over, what a change may switch off."""

import pytest

from backend.harness import Action, ActionKind
from backend.harness.health import switches_off
from backend.harness.wording import change_lines

from .kube_fakes import replica_set, shop
from .test_object_changes import cluster_with_objects, configmap, ready_change, state
from .test_resolved import run
from .test_rollback import action as rollback, executor
from .test_template_changes import patch, scheduling, strategy, READY


def test_a_value_cannot_forge_a_line_or_hide_text_in_the_approval():
    a = configmap(data={"A": "x\n  restart shop/other\x1b[2K\x1b[1A‮evil", "B": "first\nsecond"})
    lines = change_lines({"actions": [a.model_dump(mode="json")]})
    said = "\n".join(lines)
    assert "\x1b" not in said and "‮" not in said
    for line in said.split("\n"):
        assert not line.startswith("  restart")  # a continuation is marked as part of the value
    assert "| second" in said


@pytest.mark.parametrize("change,theirs", [
    (patch(args=["serve"]), lambda spec: spec["template"]["spec"]["containers"][0].update(env=[{"name": "HOTFIX",
                                                                                               "value": "1"}])),
    (scheduling(node_selector={"disk": "ssd"}), lambda spec: spec["template"]["spec"]["nodeSelector"].update(hot="1")),
    (patch(probes={"readiness": READY}), lambda spec: spec["template"]["spec"]["containers"][0].update(
        lifecycle={"preStop": {"exec": {"command": ["/drain"]}}})),
], ids=["env added", "selector added", "hook added"])
def test_an_undo_leaves_what_somebody_added_meanwhile(change, theirs):
    cluster = shop()
    ex = executor(cluster)
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    theirs(cluster.objects[("deployment", "shop", "checkout")]["spec"])
    cluster.writes.clear()
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "left as it is" in undone.detail and not cluster.writes


@pytest.mark.parametrize("change", [patch(probes={"readiness": READY}), strategy(type="RollingUpdate", max_surge=1)],
                         ids=["probe", "strategy"])
def test_server_defaults_do_not_count_as_somebody_elses_change(change):
    cluster = shop()
    ex = executor(cluster)
    before = cluster.get("deployment", "checkout")["spec"]
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    spec = cluster.objects[("deployment", "shop", "checkout")]["spec"]
    probe = spec["template"]["spec"]["containers"][0].get("readinessProbe")
    if probe:
        probe.update(timeoutSeconds=1, successThreshold=1, failureThreshold=3)
        probe["httpGet"]["scheme"] = "HTTP"
    else:
        spec["strategy"]["rollingUpdate"]["maxUnavailable"] = "25%"
    assert run(ex.rollback(change, snap)).ok
    assert cluster.get("deployment", "checkout")["spec"] == before


@pytest.mark.parametrize("today,then", [
    ({"automountServiceAccountToken": False}, {"automountServiceAccountToken": True}),
    ({"securityContext": {"runAsUser": 1000}}, {"securityContext": {"runAsUser": 0}}),
    ({}, {"shareProcessNamespace": True}),
], ids=["token mounted again", "root again", "shared processes"])
def test_a_rollback_never_brings_back_more_access(today, then):
    cluster = shop(**today)
    dep = cluster.objects[("deployment", "shop", "checkout")]
    cluster.add("replicaset", replica_set(dep, "2", image="shop/checkout:1.9", **then))
    with pytest.raises(Exception, match="more access"):
        run(executor(cluster).prepare_action(rollback()))


def _pod(**container):
    return {"containers": [{"name": "app", **container}]}


@pytest.mark.parametrize("new", [{"initialDelaySeconds": 3600}, {"periodSeconds": 600}, {"failureThreshold": 100}],
                         ids=["delay", "period", "threshold"])
def test_a_liveness_check_pushed_far_away_is_switched_off(new):
    probe = {"tcpSocket": {"port": 1}}
    assert "liveness" in switches_off(_pod(livenessProbe=probe), _pod(livenessProbe={**probe, **new}))


def test_a_slow_start_given_more_time_is_still_a_check():
    probe = {"tcpSocket": {"port": 1}}
    assert switches_off(_pod(livenessProbe=probe), _pod(livenessProbe={**probe, "initialDelaySeconds": 60})) is None
    assert switches_off(_pod(startupProbe=probe), _pod(startupProbe={**probe, "failureThreshold": 60})) is None


def test_an_undo_that_did_not_happen_is_never_reported_as_rolled_back():
    from backend.harness.receipts import build, render_markdown

    from .test_rollback import referee, submission

    cluster = cluster_with_objects()

    class Unchanged:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 40.0

    ref, agent, cluster = referee(cluster, metrics=Unchanged())
    events = []
    ref.harness.subscribe(events.append)
    apply = ref.harness.executor.apply

    async def apply_then_someone_edits(action, snap):
        result = await apply(action, snap)
        cluster.patch("service", "checkout", "shop", {"spec": {"selector": {"app": "theirs"}}})
        return result

    ref.harness.executor.apply = apply_then_someone_edits
    r = run(ref.submit(submission(service={"name": "checkout", "selector": {"app": "checkout"}}), agent))
    out = run(ref.approve(r["submission_id"], "alice", changes_production=True))
    assert out["outcome"] in ("refuted", "aborted") and "NOT UNDONE" in out["detail"]
    sentence = out["verdict"]["sentence"]
    assert "could not be undone" in sentence and "rolled back" not in sentence.lower()
    assert out["verdict"]["production_touched"] is True
    assert any(e["type"] == "needs_attention" for e in events)
    assert "NOT UNDONE" in render_markdown(build(ref.harness.memory.get_attempt(r["contract_id"]), None))
    assert state(cluster, "service")["selector"] == {"app": "theirs"}
