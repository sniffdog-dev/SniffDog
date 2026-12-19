"""What a run against a real cluster showed: errors that quote the whole object, undo over other people's edits and
where it wrongly refused, "resolved" while callers were refused, and a fix reverted before it was ever tried."""

import asyncio
import copy
import json

import pytest
from kubernetes.client.exceptions import ApiException

from backend.harness import Action, ActionKind, FixMemory, Outcome
from backend.harness.changes import matches
from backend.harness.masking import mask_text
from backend.harness.redaction import redact_text
from backend.harness.wording import change_lines

from .kube_fakes import deployment, shop
from .test_object_changes import netpol, service
from .test_resolved import broken, contract, harness, patch, run
from .test_rollback import action as rollback
from .test_rollback import executor
from .test_template_changes import patch as template_patch
from .test_template_changes import strategy

SECRET = "hunter2-plant"


def api_error(message: str, status: int = 422, reason: str = "Unprocessable Entity") -> ApiException:
    """An error as the client library raises it: headers and the whole Status body are part of its text."""
    error = ApiException(status=status, reason=reason)
    error.body = json.dumps({"kind": "Status", "status": "Failure", "message": message, "reason": "Invalid",
                             "details": {"causes": [{"reason": "FieldValueInvalid", "message": message}]},
                             "code": status})
    error.headers = {"Audit-Id": "3beb895a"}
    return error


def quoted_dump() -> str:
    """What the server says when a patched object can't be read back: all of it, as one quoted string."""
    obj = {"kind": "Deployment", "spec": {"template": {"spec": {"containers": [{"env": [
        {"name": "DB_PASSWORD", "value": SECRET}, {"name": "CFG", "value": json.dumps({"password": SECRET})}],
        "args": ["--password", SECRET]}]}}}}
    return (f'"" is invalid: patch: Invalid value: {json.dumps(json.dumps(obj))}: json: cannot unmarshal string into Go '
            "struct field Affinity.spec.template.spec.affinity.nodeAffinity of type v1.NodeAffinity")


GO_DUMP = ('Deployment.apps "checkout" is invalid: spec.template.spec.containers: Invalid value: []core.Container{'
           'core.Container{Name:"app", Args:[]string{"--password", "' + SECRET + '"}, Env:[]core.EnvVar{core.EnvVar{'
           'Name:"X", Value:"' + SECRET + '"}}}}: must be unique')


def refusing(cluster, error):
    def patch_it(name, ns, body, dry_run=None):
        raise error

    cluster.apps.patch_namespaced_deployment = patch_it
    return cluster


# ── F1: an error never carries the object it was about ───────────────────────

@pytest.mark.parametrize("message,said", [
    (quoted_dump(), "cannot unmarshal string"), (GO_DUMP, "must be unique"),
    (f'spec.template.spec.containers[0].env[0].name: Invalid value: "{SECRET}": a valid name must consist of letters',
     "a valid name must"),
], ids=["quoted object", "struct dump", "quoted value"])
def test_an_api_error_is_passed_on_without_the_object(message, said):
    cluster = refusing(shop(), api_error(message))
    ex = executor(cluster)
    change = patch(image="a:2")
    snap = run(ex.snapshot(change))
    for result in (run(ex.dry_run(change, snap)), run(ex.apply(change, snap)), run(ex.dry_run_rollback(change, snap))):
        assert not result.ok and SECRET not in result.detail, result.detail
        assert said in result.detail and "422" in result.detail and len(result.detail) < 800
        assert "Audit-Id" not in result.detail and "HTTP response" not in result.detail


def test_no_error_path_of_a_run_carries_the_object():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)

    async def refuse(*a, **kw):
        raise api_error(quoted_dump())

    h.executor.create_arms = refuse
    c = contract(mem, patch(image="a:2"), source="agent")
    report = run(h.execute(c.id, approved_by="alice"))
    assert SECRET not in report.detail and SECRET not in json.dumps(mem.get_attempt(c.id).detail), report.detail
    assert "could not create canary arms" in report.detail and len(report.detail) < 900


# ── F2: a port number used by two protocols ──────────────────────────────────

def dns_shop():
    cluster = shop()
    cluster.objects[("service", "shop", "checkout")]["spec"]["ports"] = [
        {"name": "t", "port": 53, "protocol": "TCP", "targetPort": 5353},
        {"name": "u", "port": 53, "protocol": "UDP", "targetPort": 5353}]
    return cluster


def targets(cluster):
    return {p["protocol"]: p["targetPort"] for p in cluster.get("service", "checkout")["spec"]["ports"]}


def test_a_port_two_protocols_share_must_be_named_with_its_protocol():
    with pytest.raises(Exception, match="TCP and UDP"):
        run(executor(dns_shop()).prepare_action(service(ports=[{"port": 53, "target_port": 8053}])))


@pytest.mark.parametrize("protocol", ["TCP", "UDP"])
def test_the_port_of_one_protocol_is_changed_and_undone(protocol):
    cluster = dns_shop()
    ex = executor(cluster)
    change = run(ex.prepare_action(service(ports=[{"port": 53, "protocol": protocol, "target_port": 8053}])))
    assert protocol in "\n".join(change_lines({"actions": [change.model_dump(mode="json")]}))
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    assert targets(cluster) == {"TCP": 5353, "UDP": 5353, protocol: 8053}
    undone = run(ex.rollback(change, snap))
    assert undone.ok and "nothing to undo" not in undone.detail, undone.detail
    assert targets(cluster) == {"TCP": 5353, "UDP": 5353}


# ── F3: the cluster run's case, kept as it is ────────────────────────────────

def test_a_number_nothing_listens_on_is_never_resolved():
    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["ports"][0]["targetPort"] = "web"
    report = run(harness(cluster, mem).execute(contract(mem, service(ports=[{"port": 80, "target_port": 9999}])).id,
                                               approved_by="alice", force_before_after=True))
    assert report.outcome is not Outcome.CONFIRMED and report.resolved is not True, report.detail


# ── F4: an undo never writes over somebody else's edit ───────────────────────

def container(cluster):
    return cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]


def set_image(obj):
    obj["spec"]["template"]["spec"]["containers"][0]["image"] = "theirs:9"


@pytest.mark.parametrize("change", [
    patch(env={"MODE": "a"}), patch(image="shop/checkout:2.1"),
    patch(resources={"limits": {"memory": "512Mi"}}),
], ids=["env", "image", "resources"])
def test_a_plain_change_is_not_undone_over_a_later_edit(change):
    cluster = shop()
    ex = executor(cluster)
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    cluster.edit("deployment", "checkout", lambda o: o["spec"]["template"]["spec"]["containers"][0].update(
        imagePullPolicy="Never"))
    cluster.edit("deployment", "checkout", set_image)
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "someone else" in undone.detail, undone.detail
    assert container(cluster)["image"] == "theirs:9"


def test_a_plain_change_is_not_applied_over_an_edit_made_after_it_was_read():
    cluster = shop()
    ex = executor(cluster)
    change = patch(env={"MODE": "a"})
    snap = run(ex.snapshot(change))
    cluster.edit("deployment", "checkout", set_image)
    done = run(ex.apply(change, snap))
    assert not done.ok and container(cluster)["image"] == "theirs:9"


def test_a_scale_and_a_memory_raise_are_not_undone_over_a_later_edit():
    cluster = shop()
    ex = executor(cluster)
    scale = Action(kind=ActionKind.SCALE_DEPLOYMENT, target="checkout", namespace="shop", params={"replicas": 4})
    snap = run(ex.snapshot(scale))
    assert run(ex.apply(scale, snap)).ok
    cluster.edit("deployment", "checkout", lambda o: o["spec"].update(replicas=7))  # an autoscaler
    assert not run(ex.rollback(scale, snap)).ok
    assert cluster.get("deployment", "checkout")["spec"]["replicas"] == 7


# ── F6: what the server adds or rewrites is not somebody else ────────────────

def like_the_server(obj):
    for c in (obj.get("spec", {}).get("template", {}).get("spec", {}).get("containers") or []):
        for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
            if "grpc" in (c.get(probe) or {}):
                c[probe]["grpc"].setdefault("service", "")
        for entry in c.get("env") or []:
            if entry.get("value") == "":
                del entry["value"]
        for values in (c.get("resources") or {}).values():
            if values.get("cpu") == "0.7":
                values["cpu"] = "700m"
    hard = obj.get("spec", {}).get("hard") or {}
    if hard.get("limits.cpu") == "0.7":
        hard["limits.cpu"] = "700m"


@pytest.mark.parametrize("change", [
    template_patch(probes={"readiness": {"grpc_port": 8080}}), template_patch(env={"EMPTY": ""}, args=["serve"]),
    template_patch(resources={"limits": {"cpu": "0.7"}}, args=["serve"]),
], ids=["grpc", "empty env", "cpu"])
def test_the_undo_works_on_what_the_server_kept(change):
    cluster = shop()
    cluster.prune = like_the_server
    ex = executor(cluster)
    before = copy.deepcopy(container(cluster))
    snap = run(ex.snapshot(change))
    assert run(ex.dry_run(change, snap)).ok and run(ex.apply(change, snap)).ok
    undone = run(ex.rollback(change, snap))
    assert undone.ok, undone.detail
    assert container(cluster) == before


@pytest.mark.parametrize("now,written", [
    ({"grpc": {"port": 1, "service": ""}}, {"grpc": {"port": 1}}), ({"name": "E"}, {"name": "E", "value": ""}),
    ({"cpu": "700m"}, {"cpu": "0.7"}),
], ids=["grpc", "empty env", "cpu"])
def test_the_same_holds_when_only_what_was_sent_is_known(now, written):
    assert matches(now, written)


# ── F7: the workload's Service that selects nothing ──────────────────────────

def test_a_workload_whose_own_service_selects_nothing_is_not_resolved():
    cluster, mem = broken(), FixMemory()
    cluster.objects[("service", "shop", "checkout")]["spec"]["selector"] = {"app": "chekout"}
    report = run(harness(cluster, mem).execute(contract(mem, rollback(revision=2, from_revision=3)).id,
                                               approved_by="alice", force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED, report.detail  # the rollout is repaired, and stays repaired
    assert report.resolved is False and "selects no pods" in report.resolved_detail, report.resolved_detail
    assert container(cluster)["image"] == "shop/checkout:1.9"


@pytest.mark.parametrize("name,selector,blocks", [
    ("checkout-headless", {"app": "chekout"}, True), ("checkout", {"name": "other"}, True),
    ("payments", {"app": "payments"}, False), ("search", {"app": "checkout", "tier": "db"}, False),
    ("checkout-db", {"app": "checkout-db"}, False),
])
def test_only_a_service_meant_for_the_workload_counts(name, selector, blocks):
    cluster = shop()
    cluster.kubelet = True
    cluster.add("service", {"metadata": {"name": name}, "spec": {"selector": selector, "ports": [{"port": 80}]}}) \
        if name != "checkout" else cluster.objects[("service", "shop", "checkout")]["spec"].update(selector=selector)
    seen = run(executor(cluster).health("shop", "checkout"))
    assert bool(seen.dangling) is blocks and seen.problems == [], (seen.dangling, seen.problems)


# ── F8: a password inside escaped JSON ───────────────────────────────────────

@pytest.mark.parametrize("line", [
    json.dumps({"msg": "cfg", "body": json.dumps({"password": SECRET})}),
    json.dumps({"a": json.dumps({"b": json.dumps({"api_key": SECRET})})}),
    json.dumps({"body": json.dumps({"env": [{"name": "DB_PASSWORD", "value": SECRET}]})}),
    json.dumps({"env": [{"name": "DB_PASSWORD", "value": SECRET}]}),
], ids=["once", "twice", "escaped name and value", "name and value"])
def test_a_password_in_a_log_line_of_json_is_hidden(line):
    for out in (redact_text(line)[0], mask_text(line, random=False)):
        assert SECRET not in out, out


# ── F9: nothing lands between the check and the write ────────────────────────

CHANGES = {
    "env": patch(env={"MODE": "a"}), "args": template_patch(args=["serve"]), "strategy": strategy(type="Recreate"),
}


@pytest.mark.parametrize("kind", list(CHANGES))
def test_an_edit_that_lands_just_before_the_undo_is_kept(kind):
    cluster = shop()
    ex = executor(cluster)
    change = CHANGES[kind]
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok

    def theirs():
        cluster.edit("deployment", "checkout", set_image if kind != "strategy" else
                     lambda o: o["spec"].update(strategy={"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 3}}))

    cluster.before_write = theirs
    undone = run(ex.rollback(change, snap))
    assert not undone.ok, undone.detail
    spec = cluster.get("deployment", "checkout")["spec"]
    assert (spec["strategy"]["rollingUpdate"]["maxSurge"] == 3 if kind == "strategy"
            else spec["template"]["spec"]["containers"][0]["image"] == "theirs:9")


def test_a_change_of_status_alone_does_not_stop_the_undo():
    cluster = shop()
    ex = executor(cluster)
    change = patch(env={"MODE": "a"})
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    cluster.before_write = lambda: cluster.edit("deployment", "checkout", lambda o: o["status"].update(readyReplicas=1))
    undone = run(ex.rollback(change, snap))
    assert undone.ok and "env" not in container(cluster), undone.detail


@pytest.mark.parametrize("kind,change", [
    ("service", service(selector={"app": "checkout", "tier": "web"})),
    ("deployment", patch(env={"MODE": "a"})),
], ids=["service", "deployment"])
def test_an_object_made_again_under_the_same_name_is_left_alone(kind, change):
    cluster = shop(labels={"app": "checkout", "tier": "web"})
    ex = executor(cluster)
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    cluster.edit(kind, "checkout", lambda o: o["metadata"].update(uid="somebody-made-it-again"))
    writes = len(cluster.writes)
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "made again" in undone.detail and len(cluster.writes) == writes, undone.detail


@pytest.mark.parametrize("change", [patch(env={"MODE": "a"}), template_patch(args=["serve"])], ids=["env", "args"])
def test_a_container_added_in_front_is_said_plainly(change):
    cluster = shop()
    ex = executor(cluster)
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    mesh = {"name": "mesh", "image": "mesh:1"}
    cluster.edit("deployment", "checkout", lambda o: o["spec"]["template"]["spec"]["containers"].insert(0, mesh))
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "containers were added or moved" in undone.detail and "422" not in undone.detail
    assert cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0] == mesh


# ── F10: a number given as text ──────────────────────────────────────────────

def test_a_number_given_as_text_is_sent_as_a_number():
    change = strategy(type="RollingUpdate", max_surge="1", max_unavailable="1")
    assert change.strategy.spec()["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 1}
    assert strategy(type="RollingUpdate", max_surge="25%").strategy.spec()["rollingUpdate"] == {"maxSurge": "25%"}


# ── F5: a quota raise is judged after the pods were tried again ──────────────

class Blocked:
    """A workload of three pods under a quota of two. The controller retries after ``hears`` (the Deployment) says so;
    with a long wait between tries, a raised quota alone changes nothing for many minutes."""

    def __init__(self, cluster, *, hears=lambda dep: False, enough=3, refused_again=False):
        self.cluster, self.hears, self.enough, self.refused_again = cluster, hears, enough, refused_again
        cluster.tick = self

    def __call__(self, pods):
        hard = int(self.cluster.objects[("resourcequota", "shop", "shop-limits")]["spec"]["hard"]["pods"])
        dep = self.cluster.objects[("deployment", "shop", "checkout")]
        tried = self.hears(dep)
        if tried and self.refused_again and not self.cluster.events:
            self.cluster.events.append({"metadata": {"name": "checkout-h3.2"}, "reason": "FailedCreate", "count": 1,
                                        "involvedObject": {"kind": "ReplicaSet", "name": "checkout-h3"},
                                        "message": "exceeded quota", "lastTimestamp": "2026-12-19T12:00:00Z"})
        room = min(hard, self.enough) if tried else 2
        del pods[room:]


def quota_run(**behaviour):
    cluster, mem = shop(), FixMemory()
    cluster.kubelet = True
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["replicas"] = 3
    cluster.add("resourcequota", {"metadata": {"name": "shop-limits"}, "spec": {"hard": {"pods": "2"}}})
    Blocked(cluster, **behaviour)
    change = Action(kind=ActionKind.PATCH_QUOTA, target="checkout", namespace="shop",
                    quota={"name": "shop-limits", "hard": {"pods": "4"}})
    h = harness(cluster, mem)
    c = contract(mem, change)
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    hard = cluster.get("resourcequota", "shop-limits")["spec"]["hard"]["pods"]
    return cluster, report, hard, mem.get_attempt(c.id)


def nudged(dep):
    return "sniffdog.ai/retry" in (dep["metadata"].get("annotations") or {})


def test_the_refused_pods_are_tried_again_at_once():
    cluster, report, hard, _ = quota_run(hears=nudged)
    assert report.outcome is Outcome.CONFIRMED and hard == "4", report.detail
    template = cluster.get("deployment", "checkout")["spec"]["template"]
    assert "annotations" not in template["metadata"]  # asked for without restarting anything


def test_the_approval_says_the_pods_will_be_asked_for_again():
    change = Action(kind=ActionKind.PATCH_QUOTA, target="checkout", namespace="shop",
                    quota={"name": "shop-limits", "hard": {"pods": "4"}})
    assert "tried again" in "\n".join(change_lines({"actions": [change.model_dump(mode="json")]}))


def test_a_raise_nothing_was_tried_under_is_kept_and_not_shown():
    _, report, hard, attempt = quota_run()
    assert report.outcome is Outcome.INCONCLUSIVE and hard == "4", report.detail
    assert "not shown" in report.detail and "no pod has been tried" in report.detail and not report.rollbacks
    assert attempt.detail.get("kept") is True and report.resolved is not True


def test_a_raise_that_was_tried_and_refused_again_is_undone():
    _, report, hard, attempt = quota_run(hears=nudged, enough=2, refused_again=True)
    assert report.outcome is Outcome.REFUTED and hard == "2", report.detail
    assert not attempt.detail.get("kept")


def test_the_verdict_of_a_kept_raise_does_not_say_it_was_rolled_back():
    from backend.harness.referee import verdict_view

    _, _, _, attempt = quota_run()
    view = verdict_view({"id": "sub_1", "agent": "agent:bits", "status": "inconclusive", "verification": "canary",
                         "promotion": "applied_as_test", "reason": "", "contract_id": attempt.contract.id}, attempt)
    assert "still applied" in view["sentence"] and "rolled back" not in view["sentence"]
    assert view["production_touched"] is True
    assert netpol and deployment


@pytest.mark.parametrize("change", [
    {"change": [{"container": "app", "env": {"A": "1"}}, {"container": "app", "image": "a:2"}]},
    {"rollback": True, "change": [{"container": "app", "env": {"A": "1"}}]},
], ids=["one container twice", "rollback and a container"])
def test_two_actions_that_write_the_same_thing_are_refused_at_submission(change):
    from backend.harness.referee import Refused

    from .test_rollback import referee, submission

    ref, agent, cluster = referee()
    sent = submission(change=change.get("change") or [], **{k: v for k, v in change.items() if k == "rollback"})
    with pytest.raises(Refused, match="once|on its own"):
        run(ref.submit(sent, agent))
    assert not cluster.writes


def test_a_kept_raise_says_so_when_it_cannot_tell():
    _, report, _, _ = quota_run()
    assert "as far as can be seen" in report.detail


# ── ports written by position, and then reordered ────────────────────────────

def reordered(cluster):
    cluster.objects[("service", "shop", "checkout")]["spec"]["ports"].reverse()


def shared_number_change(cluster):
    ex = executor(cluster)
    change = run(ex.prepare_action(service(ports=[{"port": 53, "protocol": "UDP", "target_port": 8053}])))
    return ex, change, run(ex.snapshot(change))


def test_an_undo_after_the_ports_were_reordered_says_it_was_not_undone_and_why():
    cluster = dns_shop()
    ex, change, snap = shared_number_change(cluster)
    assert run(ex.apply(change, snap)).ok
    reordered(cluster)
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "not undone" in undone.detail and "order" in undone.detail, undone.detail
    assert "422" not in undone.detail and targets(cluster) == {"TCP": 5353, "UDP": 8053}


def test_a_change_to_ports_reordered_since_the_approval_writes_nothing_and_says_why():
    cluster = dns_shop()
    ex, change, snap = shared_number_change(cluster)
    reordered(cluster)
    applied = run(ex.apply(change, snap))
    assert not applied.ok and "order" in applied.detail and "422" not in applied.detail, applied.detail
    assert targets(cluster) == {"TCP": 5353, "UDP": 5353}


def test_ports_reordered_and_already_back_need_no_undo():
    cluster = dns_shop()
    ex, change, snap = shared_number_change(cluster)
    reordered(cluster)
    assert run(ex.rollback(change, snap)).ok
