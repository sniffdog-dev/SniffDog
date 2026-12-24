"""What may come between a test on a workload's own pods and its end: somebody else, another pod, this program's own death.

Whoever does it is never written over. Nothing of the test stays behind, neither on the workload nor beside it, and what is
said about it is what is known."""

import copy
import json

import pytest

from backend.harness import kinds
from backend.harness.parts import APPLIED, MARK, mark_text, read_mark
from backend.harness.policy import AutonomyPolicy
from backend.harness.referee import NotPromotable, Refused
from sniffdog.mcp import next_step

from .kube_controllers import daemon_set, ready, stateful_set, worker
from .kube_fakes import ApiError
from .test_first_hour import connected, shop  # noqa: F401
from .test_kinds import env_level, rig, run, small_cache
from .test_parts import (HELD, KINDS, NODES, abandoned, approve, deploy, interfere, jobs_of, later, left_over, spec_of, start,
                         versions)

SMALL = {"name": "CACHE", "value": "small"}


def the(cluster, name):
    return cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))]


def mark(cluster, name):
    return (the(cluster, name)["metadata"].get("annotations") or {}).get(MARK)


def put_spec(cluster, name, spec):
    """Somebody puts the whole spec there, as a tool that keeps the cluster like Git does. Annotations it doesn't know stay."""
    kind, plain = kinds.split(name)
    cluster.patch(kind, plain, "shop", [{"op": "replace", "path": "/spec", "value": copy.deepcopy(spec)}])


def join(cluster, node):
    cluster.add("node", {"metadata": {"name": node, "namespace": "", "labels": {"kubernetes.io/hostname": node}}})


def again(ref, name):
    """The same fix, submitted once more by another agent."""
    agent, _ = ref.workspace.create_agent("second")
    return run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))


def away(ref, cluster, name):
    """How many of its pods were not ready at once, at any time from here on."""
    most, tick = [0], ref.harness._sleep

    async def sleep(seconds):
        await tick(seconds)
        pods = cluster.pods_of(name).values()
        most[0] = max(most[0], the(cluster, name)["spec"].get("replicas", len(cluster_nodes(cluster))) - sum(map(ready, pods)))

    ref.harness._sleep = sleep
    return most


def cluster_nodes(cluster):
    return [k for k in cluster.objects if k[0] == "node"]


# ── somebody puts it back, or changes it ─────────────────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("early", [True, False])
def test_somebody_puts_the_whole_spec_back_in_the_middle(name, obj, early):
    ref, cluster, _, r = start(obj, name)
    was, old = spec_of(cluster, name), versions(cluster, name)
    # while its pods come up: a DaemonSet restarts the unchanged ones first, so the change is on it later
    interfere(ref, 70 if not early else 35 if name == "daemonset/agent" else 10, lambda: put_spec(cluster, name, was))
    done = approve(ref, r)
    later(ref, 120)
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and all(map(ready, cluster.pods_of(name).values()))
    assert mark(cluster, name) is None and left_over(cluster) == []  # it took our strategy off, and not our mark
    assert done["outcome"] == "inconclusive", done
    assert "was put back as it was while the test ran, and not by this test" in done["detail"], done["detail"]
    assert "timer" not in done["verdict"]["sentence"] and "did not come up" not in done["detail"]
    assert again(ref, name)["status"] == "awaiting_approval"  # nothing stands in the way of the next one


@pytest.mark.parametrize("name,obj", HELD)
def test_somebody_puts_the_whole_spec_back_while_it_waits_to_be_shipped(name, obj):
    ref, cluster, _, r = start(obj, name)
    was, old = spec_of(cluster, name), versions(cluster, name)
    assert approve(ref, r)["verdict"]["part"]["state"] == "held"
    put_spec(cluster, name, was)
    assert again(ref, name)["status"] == "awaiting_approval"  # whoever looks next takes off what is left
    later(ref, 120)
    assert spec_of(cluster, name) == was and versions(cluster, name) == old
    assert mark(cluster, name) is None and left_over(cluster) == []
    assert ref.view(r["submission_id"])["part"]["state"] == "back"


@pytest.mark.parametrize("name,obj", KINDS)
def test_somebody_takes_only_the_hold_off(name, obj):
    """Then the change goes to every pod, and nobody has agreed to that: it is taken back, and their strategy stays."""
    ref, cluster, _, r = start(obj, name)
    was, old = spec_of(cluster, name), versions(cluster, name)
    field = "strategy" if name == "mailer" else "updateStrategy"
    mine = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 2, "maxSurge": 0 if name == "daemonset/agent" else 1} if (
        name != "statefulset/db") else {"partition": 0}}

    def loose():
        spec = spec_of(cluster, name)
        put_spec(cluster, name, {**{k: v for k, v in spec.items() if k != "paused"}, field: mine})

    interfere(ref, 70, loose)
    done = approve(ref, r)
    later(ref, 200)
    assert done["outcome"] == "inconclusive" and "was changed by something else while the test ran" in done["detail"], done["detail"]
    assert spec_of(cluster, name) == {**was, field: mine} and versions(cluster, name) == old
    assert mark(cluster, name) is None and left_over(cluster) == []
    said = " ".join(ref.harness.memory.get_attempt(r["contract_id"]).detail["rollbacks"])
    assert "Somebody had taken the hold off, so more of its pods may have run the change" in said


def test_a_broken_pod_of_ours_does_not_keep_somebody_elses_version_waiting():
    """A StatefulSet waits for a broken pod before it replaces any. Theirs would wait for ours."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    cluster.why_broken = lambda spec: "CrashLoopBackOff" if SMALL in spec["containers"][0]["env"] and "theirs" not in (
        spec["containers"][0]["image"]) else None
    was = spec_of(cluster, "statefulset/db")
    clean = {**was, "template": copy.deepcopy(was["template"])}
    clean["template"]["spec"]["containers"][0]["image"] = "shop/theirs:9"
    deleted, delete = [], cluster.core.delete_namespaced_pod
    cluster.core.delete_namespaced_pod = lambda name, *a, **k: (deleted.append(name), delete(name, *a, **k))[1]
    interfere(ref, 20, lambda: put_spec(cluster, "statefulset/db", clean))
    approve(ref, r)
    later(ref, 300)
    assert deleted == ["db-4"] and spec_of(cluster, "statefulset/db") == clean
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of("statefulset/db").values()} == {"shop/theirs:9"}


def test_no_pod_of_somebody_elses_rollout_is_deleted():
    """They roll out a version that breaks its first pod, and then the next one, which waits for that pod. Both are theirs to see
    through: no pod but ours is taken away."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    cluster.why_broken = lambda spec: "ImagePullBackOff" if "theirs:9" in spec["containers"][0]["image"] else None
    deleted, delete = [], cluster.core.delete_namespaced_pod
    cluster.core.delete_namespaced_pod = lambda name, *a, **k: (deleted.append(name), delete(name, *a, **k))[1]

    def twice():
        deploy(cluster, "statefulset/db")
        later(ref, 30)
        deploy(cluster, "statefulset/db", "shop/theirs:10")
        later(ref, 1)

    interfere(ref, 70, twice)
    done = approve(ref, r)
    assert "was changed by something else" in done["detail"], done["detail"]
    assert deleted == [] and mark(cluster, "statefulset/db") is None and left_over(cluster) == []


# ── somebody edits the version that has the change in it ─────────────────────

def restarts(cluster, name):
    """kubectl rollout restart."""
    kind, plain = kinds.split(name)
    cluster.patch(kind, plain, "shop", {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": "2026-12-24T10:00:00Z"}}}}})


def sets_image(cluster, name):
    """kubectl set image: one field of whatever is there."""
    spec = spec_of(cluster, name)
    spec["template"]["spec"]["containers"][0]["image"] = "shop/theirs:9"
    put_spec(cluster, name, spec)


def applies(cluster, name, env, image="shop/theirs:9"):
    """kubectl apply: what the file says is set, what it doesn't mention is left as it is, and the file is kept with the workload."""
    spec = spec_of(cluster, name)
    container = spec["template"]["spec"]["containers"][0]
    container["image"], container["env"] = image, [*(e for e in container["env"] if e["name"] not in {x["name"] for x in env}), *env]
    kind, plain = kinds.split(name)
    cluster.patch(kind, plain, "shop", {"metadata": {"annotations": {APPLIED: a_file(env, image)}}})
    put_spec(cluster, name, spec)


def a_file(env, image="shop/ours:1"):
    return json.dumps({"spec": {"template": {"spec": {"containers": [{"name": "app", "image": image, "env": env}]}}}})


def with_the_change(cluster, name):
    return sum(SMALL in p["spec"]["containers"][0]["env"] for p in cluster.pods_of(name).values())


def theirs_everywhere(cluster, name, what):
    pods = cluster.pods_of(name).values()
    return all(ready(p) and (p["spec"]["containers"][0]["image"] == "shop/theirs:9" if what is not restarts else
                             "kubectl.kubernetes.io/restartedAt" in p["metadata"].get("annotations", {})) for p in pods)


def held_nowhere(cluster, name, was):
    now = spec_of(cluster, name)
    return {k: v for k, v in now.items() if k != "template"} == {k: v for k, v in was.items() if k != "template"} and mark(cluster, name) is None


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("what", [restarts, sets_image])
def test_a_restart_or_a_new_image_does_not_spread_the_change(name, obj, what):
    """Their version is then the tested one and their own edit. Only theirs goes to the pods."""
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    interfere(ref, 70, lambda: what(cluster, name))
    done = approve(ref, r)
    later(ref, 400)
    assert "was changed by something else while the test ran" in done["detail"], done["detail"]
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, what)
    assert held_nowhere(cluster, name, was) and left_over(cluster) == []
    assert "their version stays, without the tested change" in " ".join(ref.harness.memory.get_attempt(r["contract_id"]).detail["rollbacks"])


@pytest.mark.parametrize("name,obj", HELD)
@pytest.mark.parametrize("what", [restarts, sets_image])
def test_nor_does_it_while_the_change_waits_to_be_shipped(name, obj, what):
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    approve(ref, r)
    what(cluster, name)
    assert cluster.batch.fire(jobs_of(cluster)["guard"]) is None  # the job in the cluster that waits for just that
    later(ref, 400)
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, what) and held_nowhere(cluster, name, was)
    run(ref.harness.held_part(r["contract_id"]))
    assert ref.view(r["submission_id"])["part"]["state"] == "over"


@pytest.mark.parametrize("name,obj", KINDS)
def test_nor_does_it_when_nobody_is_left_on_this_side(name, obj):
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    abandoned(ref, r, 100)
    sets_image(cluster, name)
    assert "it still has the change" in cluster.batch.fire(jobs_of(cluster)["lift"])
    assert cluster.batch.fire(jobs_of(cluster)["back"]) is None
    later(ref, 400)
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, sets_image) and held_nowhere(cluster, name, was)


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("same", [True, False])
def test_what_somebody_applies_from_a_file_is_theirs(name, obj, same):
    """With the same setting in it, it is theirs now and stays. Without it, it is still ours, and goes."""
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    interfere(ref, 70, lambda: applies(cluster, name, [SMALL] if same else []))
    approve(ref, r)
    later(ref, 400)
    pods = len(cluster.pods_of(name))
    assert with_the_change(cluster, name) == (pods if same else 0) and theirs_everywhere(cluster, name, applies)
    assert held_nowhere(cluster, name, was) and left_over(cluster) == []
    view = ref.view(r["submission_id"])
    assert view["part"]["state"] == ("kept" if same else "over"), view["sentence"]
    assert ("has the change in it by now, for all of its pods" in view["sentence"]) == same, view["sentence"]


@pytest.mark.parametrize("name,obj", HELD)
def test_the_next_image_from_a_file_does_not_spread_the_change_either(name, obj):
    """While it waits, a job in the cluster looks after it, and can't read files. One that brings anything new most likely says
    nothing of the change, which kubectl leaves in then."""
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    approve(ref, r)
    applies(cluster, name, [])
    assert cluster.batch.fire(jobs_of(cluster)["guard"]) is None
    later(ref, 400)
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, applies) and held_nowhere(cluster, name, was)


@pytest.mark.parametrize("name,obj", HELD)
def test_a_file_with_the_same_setting_while_it_waits_has_the_last_word(name, obj):
    """Somebody has put the change into their own file and applied that: nothing else is new, so it is about this change."""
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    approve(ref, r)
    applies(cluster, name, [SMALL], image="shop/db:2.0" if name == "statefulset/db" else "shop/mailer:2.0")
    jobs = jobs_of(cluster)
    assert "somebody has applied a file with this change" in cluster.batch.fire(jobs["back"])
    assert cluster.batch.fire(jobs["lift"]) is None
    later(ref, 400)
    assert with_the_change(cluster, name) == len(cluster.pods_of(name)) and held_nowhere(cluster, name, was)
    assert run(ref.harness.held_part(r["contract_id"])) is None
    view = ref.view(r["submission_id"])
    assert view["part"]["state"] == "kept" and view["sentence"].endswith("has the change in it by now, for all of its pods."), view["sentence"]
    assert "there is nothing left to ship" in next_step(view)
    with pytest.raises(NotPromotable, match="runs this change already, on all of its pods: there is nothing left to ship"):
        run(ref.promote(r["submission_id"], approved_by="alice"))
    assert with_the_change(cluster, name) == len(cluster.pods_of(name)) and ref.view(r["submission_id"])["promotion"] in (None, "")


# ── whether it may wait for the hour ─────────────────────────────────────────

BIG = {"name": "CACHE", "value": "big"}
DEPLOYED = [("statefulset/db", stateful_set("db", 5, env={"CACHE": "big"})), ("mailer", worker("mailer", 6, env={"CACHE": "big"}))]


@pytest.mark.parametrize("name,obj", DEPLOYED)
@pytest.mark.parametrize("env", [[SMALL], [BIG]])
def test_after_a_deploy_from_a_file_that_names_the_setting_there_is_what_the_file_says(name, obj, env):
    """It helped, so somebody puts it into their file and deploys, with the next image as every deploy of theirs. Nobody may take it
    out of that again. And where the file still says what it said before, that is what counts."""
    obj = copy.deepcopy(obj)
    obj["metadata"].setdefault("annotations", {})[APPLIED] = a_file([BIG])
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    assert r["part"]["stays"] is True, r["part"]
    assert approve(ref, r)["verdict"]["part"]["state"] == "held"
    applies(cluster, name, env)
    jobs = jobs_of(cluster)
    assert "somebody has applied a file with this change" in cluster.batch.fire(jobs["guard"])
    assert cluster.batch.fire(jobs["lift"]) is None
    later(ref, 400)
    assert with_the_change(cluster, name) == (len(cluster.pods_of(name)) if env == [SMALL] else 0)
    assert theirs_everywhere(cluster, name, applies) and held_nowhere(cluster, name, was)
    run(ref.harness.held_part(r["contract_id"]))
    assert ref.view(r["submission_id"])["part"]["state"] == ("kept" if env == [SMALL] else "over")


@pytest.mark.parametrize("name,obj", DEPLOYED)
def test_a_new_image_by_hand_does_not_spread_it_there_either(name, obj):
    obj = copy.deepcopy(obj)
    obj["metadata"].setdefault("annotations", {})[APPLIED] = a_file([BIG])
    ref, cluster, _, r = start(obj, name)
    approve(ref, r)
    sets_image(cluster, name)
    assert cluster.batch.fire(jobs_of(cluster)["guard"]) is None
    later(ref, 400)
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, sets_image)


def by(manager, operation="Update", **more):
    return {"manager": manager, "operation": operation, "apiVersion": "apps/v1", "fieldsType": "FieldsV1", "fieldsV1": {"f:spec": {}}, **more}


HANDS = [by("kubectl-create"), by("kubectl-client-side-apply"), by("kubectl-set"), by("sniffdog"),
         by("kube-controller-manager", subresource="status"), by("some-scaler", subresource="scale")]


@pytest.mark.parametrize("name,obj", DEPLOYED)
@pytest.mark.parametrize("meta,stays", [
    ({}, True), ({"managedFields": HANDS}, True),
    ({"managedFields": HANDS, "annotations": {APPLIED: a_file([BIG])}}, True),
    ({"annotations": {APPLIED: a_file([])}}, False),  # it says nothing about the setting, so nobody can tell after a deploy
    ({"annotations": {APPLIED: a_file([{"name": "OTHER", "value": "1"}])}}, False),
    ({"annotations": {APPLIED: "not what kubectl writes"}}, False),
    ({"managedFields": [*HANDS, by("their-pipeline", "Apply")]}, False),
    ({"managedFields": [by("kubectl", "Apply")]}, False),  # kubectl apply --server-side
    ({"managedFields": [by("helm")]}, False), ({"managedFields": [by("Terraform")]}, False), ({"managedFields": [by("kubectl-replace")]}, False),
    ({"labels": {"app.kubernetes.io/managed-by": "Helm"}}, False), ({"annotations": {"meta.helm.sh/release-name": "shop"}}, False)])
def test_a_part_only_waits_where_it_is_clear_afterwards_whose_setting_it_is(name, obj, meta, stays):
    """The next deploy may have the change in it, because it helped, or may know nothing of it. Where nobody could tell the two
    apart, the pods go back at once, and shipping starts from there."""
    obj = copy.deepcopy(obj)
    obj["metadata"] = {**obj["metadata"], **{k: {**obj["metadata"].get(k, {}), **v} if isinstance(v, dict) else copy.deepcopy(v)
                                             for k, v in meta.items()}}
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    said = ref.view(r["submission_id"])["sentence"]
    assert r["part"]["stays"] is stays and ("is your next decision" in said) is not stays, said
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == ("held" if stays else "back"), done
    if not stays:
        assert spec_of(cluster, name) == was and with_the_change(cluster, name) == 0 and left_over(cluster) == []


@pytest.mark.parametrize("name,obj", DEPLOYED)
def test_who_was_told_that_it_goes_back_does_not_find_it_waiting(name, obj):
    """The file names the setting by the time of the yes. But that yes was for a change that does not stay."""
    obj = copy.deepcopy(obj)
    obj["metadata"].setdefault("annotations", {})[APPLIED] = a_file([])
    ref, cluster, _, r = start(obj, name)
    assert r["part"]["stays"] is False
    the(cluster, name)["metadata"]["annotations"][APPLIED] = a_file([BIG])
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back" and left_over(cluster) == [], done


@pytest.mark.parametrize("name,obj", DEPLOYED)
def test_a_change_that_can_not_be_read_beforehand_is_no_reason_not_to_ask(name, obj):
    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=env_level, nodes=NODES)
    plan = ref.harness.plan_part

    async def without(contract):
        async def fails(action):
            raise ValueError("there is no earlier version of it")

        snapshot, ref.harness.executor.snapshot = ref.harness.executor.snapshot, fails
        try:
            return await plan(contract)
        finally:
            ref.harness.executor.snapshot = snapshot

    ref.harness.plan_part = without
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    assert r["status"] == "awaiting_approval" and r["part"]["stays"] is False, r


def test_a_setting_that_the_change_adds_is_in_no_file_yet():
    obj = copy.deepcopy(DEPLOYED[0][1])
    obj["metadata"].setdefault("annotations", {})[APPLIED] = a_file([BIG])
    ref, agent, cluster, _ = rig(obj, level=env_level)
    change = [{"container": "app", "env": {"CACHE": "small", "LIMIT": "64"}}]
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}, change=change), agent))
    assert r["status"] == "awaiting_approval" and r["part"]["stays"] is False, r


# ── it is deleted ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("when", [8, 70])
@pytest.mark.parametrize("back", [False, True])
def test_the_workload_is_deleted_in_the_middle(name, obj, when, back):
    ref, cluster, _, r = start(obj, name)
    kind, plain = kinds.split(name)

    def delete():
        cluster.delete(kind, plain, "shop")
        if back:
            cluster.add(kind, copy.deepcopy(dict(KINDS)[name]))

    interfere(ref, when, delete)
    began = ref.harness._clock()
    done = approve(ref, r)
    assert ref.harness._clock() - began <= when + 15  # seen at the next look, and not waited for
    where = kinds.where("shop", name)
    assert f"{where} was deleted {'and made again ' if back else ''}while the test ran" in done["detail"], done["detail"]
    assert done["outcome"] == "inconclusive" and left_over(cluster) == []
    view = ref.view(r["submission_id"])
    assert view["part"]["state"] == ("again" if back else "gone") and "back as" not in view["sentence"], view["sentence"]
    assert view["outcome"] == "inconclusive"  # decided, and not waiting for an approval again
    if back:
        assert spec_of(cluster, name) == dict(KINDS)[name]["spec"] and mark(cluster, name) is None


@pytest.mark.parametrize("name,obj", HELD)
def test_another_cluster_says_nothing_about_a_part_that_waits(name, obj):
    """A workload of that name does not exist there, or is another one. The part is still where it was."""
    ref, cluster, _, r = start(obj, name)
    here = ["one"]

    async def which():
        return here[0]

    ref.harness.executor._cluster = which
    approve(ref, r)
    kept = the(cluster, name)
    here[0] = "two"
    del cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))]
    assert run(ref.harness.held_part(r["contract_id"])) is None
    assert ref.view(r["submission_id"])["part"]["state"] == "held"
    here[0] = "one"
    cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))] = kept
    assert run(ref.harness.held_part(r["contract_id"])) is not None
    assert run(ref.promote(r["submission_id"], approved_by="alice"))["promotion"] == "applied"


# ── more pods get it than was agreed to ──────────────────────────────────────

def test_a_node_that_joins_ends_the_test_of_a_daemon_set():
    ref, cluster, _, r = start(daemon_set("agent"), "daemonset/agent")
    said = ref.view(r["submission_id"])["sentence"]
    assert "A node that joins during these minutes gets the change too; then the test ends, and everything goes back." in said
    old = versions(cluster, "daemonset/agent")[0]
    interfere(ref, 90, lambda: join(cluster, "node-7"))
    done = approve(ref, r)
    assert "got the change too, and that is more than was agreed to: a node has joined" in done["detail"], done["detail"]
    later(ref, 60)
    assert versions(cluster, "daemonset/agent") == [old] * 8 and left_over(cluster) == [] and done["verdict"]["put_back"] is True


def test_a_pod_of_a_daemon_set_that_starts_again_by_itself_ends_the_test():
    ref, cluster, _, r = start(daemon_set("agent"), "daemonset/agent")
    old, untouched = versions(cluster, "daemonset/agent")[0], set(NODES) - set(r["part"]["changed"]) - set(r["part"]["unchanged"])

    def crash():
        victim = next(n for n, p in cluster.pods_of("daemonset/agent").items() if p["spec"]["nodeName"] in untouched)
        cluster.delete_pod(victim, "shop")

    interfere(ref, 90, crash)
    done = approve(ref, r)
    assert "more than was agreed to" in done["detail"], done["detail"]
    later(ref, 60)
    assert versions(cluster, "daemonset/agent") == [old] * 7 and left_over(cluster) == []


@pytest.mark.parametrize("when", [4, 90])
def test_an_autoscaler_acts_during_the_test(when):
    """Pods it adds to a Deployment are shared out among its versions, so one more may get the change."""
    ref, agent, cluster, _ = rig(worker("mailer", 6), level=env_level, nodes=NODES)
    cluster.add("hpa", {"metadata": {"name": "mailer"}, "spec": {
        "minReplicas": 3, "maxReplicas": 12, "scaleTargetRef": {"kind": "Deployment", "name": "mailer"}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    was, old = spec_of(cluster, "mailer"), versions(cluster, "mailer")[0]
    interfere(ref, when, lambda: cluster.patch("deployment", "mailer", "shop", {"spec": {"replicas": 9}}))
    done = approve(ref, r)
    later(ref, 120)
    assert done["outcome"] == "inconclusive" and ("runs 9 pods now and not 6" if when == 4 else "more than was agreed to: it runs more pods now"
                                                  ) in done["detail"], done["detail"]
    assert spec_of(cluster, "mailer") == {**was, "replicas": 9}  # its number is not ours to put back
    assert versions(cluster, "mailer") == [old] * 9 and left_over(cluster) == [] and mark(cluster, "mailer") is None


def test_an_autoscaler_that_takes_a_compared_pod_away_ends_the_test():
    ref, agent, cluster, _ = rig(worker("mailer", 6), level=env_level, nodes=NODES)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    old = versions(cluster, "mailer")[0]
    interfere(ref, 90, lambda: cluster.patch("deployment", "mailer", "shop", {"spec": {"replicas": 3}}))
    done = approve(ref, r)
    later(ref, 120)
    assert done["outcome"] == "inconclusive" and "can't be compared any more" in done["detail"], done["detail"]
    assert versions(cluster, "mailer") == [old] * 3 and left_over(cluster) == []


# ── never two away at once ───────────────────────────────────────────────────

@pytest.mark.parametrize("policy", ["OrderedReady", "Parallel"])
@pytest.mark.parametrize("n", [3, 9])
@pytest.mark.parametrize("end", ["proven", "not proven", "without us"])
def test_a_database_never_misses_two_of_its_pods(policy, n, end):
    """Three members that need a majority: one changed and one restarted at the same time would cost them that."""
    obj = stateful_set("db", n, policy=policy)
    ref, cluster, _, r = start(obj, "statefulset/db", nodes=[f"node-{i}" for i in range(n)],
                               level=env_level if end != "not proven" else lambda pod, age: 150.0)
    old, most = versions(cluster, "statefulset/db")[0], away(ref, cluster, "statefulset/db")
    if end == "without us":
        abandoned(ref, r, 60)
        cluster.batch.fire(jobs_of(cluster)["back"])
        for _ in range(60):
            later(ref, 5)
            most[0] = max(most[0], n - sum(map(ready, cluster.pods_of("statefulset/db").values())))
    else:
        done = approve(ref, r)
        assert done["verdict"]["words"] == end, done["verdict"]["sentence"]
        if end == "proven":
            run(ref.reject(r["submission_id"], "later", by="alice"))
    assert most[0] == 1 and versions(cluster, "statefulset/db") == [old] * n


def test_the_next_pod_only_goes_when_the_last_has_settled_for_as_long_as_its_owner_wants(monkeypatch):
    from .kube_controllers import EPOCH

    ref, agent, cluster, _ = rig(stateful_set("db", 5, minReadySeconds=40), level=env_level, nodes=NODES, warm_up=900)
    r, clock = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent)), ref.harness._clock
    monkeypatch.setattr("time.time", lambda: EPOCH + clock())
    went, evict = [], cluster.core.create_namespaced_pod_eviction
    cluster.core.create_namespaced_pod_eviction = lambda name, *a: (went.append((clock(), name)), evict(name, *a))[1]
    approve(ref, r)
    (first, _), (second, _) = went
    assert second - first >= 40, went


@pytest.mark.parametrize("policy", ["OrderedReady", "Parallel"])
def test_a_set_takes_the_change_pod_by_pod_and_asks_the_budget_each_time(policy):
    ref, agent, cluster, _ = rig(stateful_set("db", 9, policy=policy), level=env_level, nodes=[f"node-{i}" for i in range(9)])
    budget = cluster.add("poddisruptionbudget", {"metadata": {"name": "db"}, "spec": {
        "maxUnavailable": 1, "selector": {"matchLabels": {"app": "db"}}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    assert r["part"]["size"] >= 2
    old, changed, tick, clock = versions(cluster, "statefulset/db")[0], [], ref.harness._sleep, ref.harness._clock
    began = clock()

    async def sleep(seconds):
        await tick(seconds)
        changed.append((clock() - began, sum(v != old for v in versions(cluster, "statefulset/db"))))

    ref.harness._sleep = sleep
    interfere(ref, 8, lambda: budget["spec"].update(maxUnavailable=0))
    interfere(ref, 120, lambda: budget["spec"].update(maxUnavailable=1))
    assert approve(ref, r)["outcome"] == "confirmed"
    assert max(n for t, n in changed if t < 120) == 1 and max(n for _, n in changed) == r["part"]["size"], changed


@pytest.mark.parametrize("at_once,why", [
    (2, "its PodDisruptionBudget mail allows no pod to be missing right now"),  # a second pod of two waits for the change
    (1, "may not go: (429) Cannot evict pod as it would violate the pod's disruption budget")])  # a pod waits for its restart
def test_a_budget_that_lets_none_go_for_too_long_is_named(at_once, why):
    ref, agent, cluster, _ = rig(worker("mailer", 12), level=env_level, nodes=NODES)
    budget = cluster.add("poddisruptionbudget", {"metadata": {"name": "mail"}, "spec": {
        "maxUnavailable": at_once, "selector": {"matchLabels": {"app": "mailer"}}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    was, old = spec_of(cluster, "mailer"), versions(cluster, "mailer")
    interfere(ref, 8, lambda: budget["spec"].update(maxUnavailable=0))
    done = approve(ref, r)
    assert "it had to wait for too long: " in done["detail"] and why in done["detail"], done["detail"]
    later(ref, 60)
    assert spec_of(cluster, "mailer") == was and versions(cluster, "mailer") == old and left_over(cluster) == []


@pytest.mark.parametrize("selector,covers", [
    ({}, True), (None, False), ({"matchLabels": {"app": "db"}}, True), ({"matchLabels": {"app": "web"}}, False),
    ({"matchExpressions": [{"key": "app", "operator": "In", "values": ["db", "x"]}]}, True),
    ({"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["db"]}]}, False),
    ({"matchExpressions": [{"key": "tier", "operator": "DoesNotExist"}]}, True),
    ({"matchExpressions": [{"key": "tier", "operator": "Exists"}]}, False)])
def test_which_pods_a_budget_is_about(selector, covers):
    ref, agent, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    for name in ("one", "two"):  # Kubernetes lets no pod go that two budgets cover
        cluster.add("poddisruptionbudget", {"metadata": {"name": name}, "spec": {"maxUnavailable": 1, "selector": selector}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    if covers:
        assert "more than one PodDisruptionBudget covers its pods (one, two)" in ref.view(r["submission_id"])["sentence"]
    else:
        assert r["status"] == "awaiting_approval"


# ── who has set which field ──────────────────────────────────────────────────

def kept_by(manager, *fields):
    return {"manager": manager, "operation": "Apply", "apiVersion": "apps/v1", "fieldsType": "FieldsV1", "fieldsV1": {f"f:{f}": {} for f in fields}}


def writes_down_who(cluster, name):
    """The server's part: whoever changes anything takes the fields. In such a write a list that comes along does not count."""
    patch = cluster.patch
    the(cluster, name)["metadata"]["managedFields"] = first = [kept_by("helm", "spec"), kept_by("kube-controller-manager", "status")]

    def patches(kind, plain, ns, body, dry_run=None):
        if kind != kinds.split(name)[0] or dry_run:
            return patch(kind, plain, ns, body, dry_run)
        before = copy.deepcopy(the(cluster, name))
        out, now = patch(kind, plain, ns, body), the(cluster, name)
        if now["spec"] != before["spec"]:
            who = "kubectl" if isinstance(body, dict) or body[0]["path"] == "/spec" else "sniffdog"  # see put_spec
            now["metadata"]["managedFields"] = [kept_by(who, "spec"), *(
                m for m in before["metadata"]["managedFields"] if m["manager"] not in ("helm", who))]
        return out

    cluster.patch = patches
    return first


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("here", [True, False])
def test_the_fields_belong_to_whoever_had_set_them(name, obj, here):
    """The server writes down who has changed a field last. Theirs would have to be fought for at the next deploy."""
    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=lambda pod, age: 150.0, nodes=NODES)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    theirs = writes_down_who(cluster, name)
    if here:
        approve(ref, r)
    else:
        abandoned(ref, r, 100)
        assert kept_by("sniffdog", "spec") in the(cluster, name)["metadata"]["managedFields"]
        assert cluster.batch.fire(jobs_of(cluster)["back"]) is None
    assert the(cluster, name)["metadata"]["managedFields"] == theirs


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("here", [True, False])
def test_what_somebody_else_has_set_since_stays_written_down_as_theirs(name, obj, here):
    """Their list is newer than the one from before the test. Only what is written down for us goes."""
    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=env_level, nodes=NODES)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    writes_down_who(cluster, name)
    if here:
        interfere(ref, 60, lambda: sets_image(cluster, name))
        approve(ref, r)
        later(ref, 400)
    else:
        abandoned(ref, r, 100)
        sets_image(cluster, name)
        cluster.batch.fire(jobs_of(cluster)["back"])
        later(ref, 400)
        if "free" in jobs_of(cluster):
            cluster.batch.fire(jobs_of(cluster)["free"])
        else:
            cluster.batch.fire(jobs_of(cluster)["end"])
    who = [m["manager"] for m in the(cluster, name)["metadata"]["managedFields"]]
    assert "kubectl" in who and "helm" not in who and ("sniffdog" not in who or not here), who
    assert with_the_change(cluster, name) == 0 and theirs_everywhere(cluster, name, sets_image) and left_over(cluster) == []


# ── whether the timer can run in this cluster at all ─────────────────────────

NO_IMAGE = ("ImagePullBackOff", "Back-off pulling image registry.k8s.io/kubectl:v1.34.1")


@pytest.mark.parametrize("name,obj", KINDS)
def test_the_timer_shows_that_it_can_run_here_before_anything_is_changed(name, obj):
    ref, cluster, _, r = start(obj, name)
    patch, tried = cluster.patch, []

    def written(kind, plain, ns, body, dry_run=None):
        if kind == kinds.split(name)[0] and not dry_run:
            tried.append([o["status"] for (k, _, _), o in cluster.objects.items() if k == "job"])
        return patch(kind, plain, ns, body, dry_run)

    cluster.patch = written
    assert approve(ref, r)["outcome"] == "confirmed"
    assert tried[0] == [{"succeeded": 1}], tried
    if name != "daemonset/agent":
        run(ref.reject(r["submission_id"], "not now", by="alice"))
    assert left_over(cluster) == []


@pytest.mark.parametrize("name,obj", KINDS)
def test_where_the_timer_can_not_run_the_fix_waits_and_the_next_yes_is_to_the_truth(name, obj):
    """"It goes back by itself, even if this computer is gone by then" was said, and is not so here."""
    ref, cluster, _, r = start(obj, name)
    was, old, evicted, evict = spec_of(cluster, name), versions(cluster, name), [], cluster.core.create_namespaced_pod_eviction
    cluster.core.create_namespaced_pod_eviction = lambda pod, *args: (evicted.append(pod), evict(pod, *args))[1]
    cluster.batch.cannot = NO_IMAGE
    with pytest.raises(Refused, match="can't be pulled there .ImagePullBackOff.*and the fix still waits") as refused:
        approve(ref, r)
    assert "Nothing was started" in str(refused.value) and spec_of(cluster, name) == was and evicted == [] and left_over(cluster) == []
    view = ref.view(r["submission_id"])
    assert view["outcome"] == "awaiting_approval" and view["part"]["back_alone"] is False and view["part"]["stays"] is False
    assert "leave this computer on until the test is over (" in view["sentence"] and "ImagePullBackOff" in view["sentence"], view["sentence"]
    assert "even if this computer is gone" not in view["sentence"]
    done = approve(ref, r)  # now they know
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back", done
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []


def test_with_another_image_the_timer_gets_another_try(monkeypatch):
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    cluster.batch.cannot = NO_IMAGE
    with pytest.raises(Refused):
        approve(ref, r)
    cluster.batch.cannot = None
    monkeypatch.setenv("SNIFFDOG_KUBECTL_IMAGE", "registry.shop.internal/kubectl:v1.34.1")
    said = " ".join(run(ref.harness.production_lines(ref.harness.memory.get_attempt(r["contract_id"]).contract)))
    assert "goes back by itself, even if this computer is gone by then" in said and "keeps it for an hour" in said, said
    assert approve(ref, r)["verdict"]["part"]["state"] == "held"
    images = {c["image"] for (k, _, _), o in cluster.objects.items() if k == "cronjob"
              for c in o["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]}
    assert images == {"registry.shop.internal/kubectl:v1.34.1"}


def test_what_could_not_be_taken_away_then_goes_at_the_next_start():
    """Such a timer can't clear itself away: nothing of it ever runs there."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    cluster.batch.cannot, disarm = NO_IMAGE, ref.harness.executor.disarm_part

    async def broken(*args):
        raise ConnectionError("no route to host")

    ref.harness.executor.disarm_part = broken
    with pytest.raises(Refused):
        approve(ref, r)
    assert "cronjob" in left_over(cluster)
    ref.harness.executor.disarm_part = disarm
    assert approve(ref, r)["outcome"] == "confirmed" and left_over(cluster) == []


def test_who_interrupts_the_trial_leaves_nothing_behind():
    import asyncio

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    was, cluster.batch.cannot = spec_of(cluster, "statefulset/db"), ("ContainerCreating", "")

    async def stopped():
        test = asyncio.ensure_future(ref.approve(r["submission_id"], by="alice", changes_production=True))
        interfere(ref, 9, test.cancel)  # Ctrl-C
        with pytest.raises(asyncio.CancelledError):
            await test

    run(stopped())
    run(ref.harness.recover_inflight())
    assert spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []


def test_argo_cd_is_only_asked_to_look_away_once_the_timer_has_shown_that_it_runs(tmp_path):
    from .test_parts import in_git

    ref, agent, cluster, _ = rig(stateful_set("db", 5, env={"CACHE": "big"}), level=env_level)
    api, _, _ = in_git(ref, cluster, tmp_path)
    before, asked = copy.deepcopy(api.app), []
    for hook in ref.harness.hooks:
        look_away = hook.before_apply

        async def noted(contract, look_away=look_away):
            asked.append(True)
            return await look_away(contract)

        hook.before_apply = noted
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    cluster.batch.cannot = NO_IMAGE
    with pytest.raises(Refused, match="and the fix still waits"):
        approve(ref, r)
    assert asked == [] and api.app == before
    cluster.batch.cannot = None
    assert approve(ref, r)["outcome"] == "confirmed" and asked == [True]


def test_a_timer_that_is_not_let_through_to_the_cluster_is_none():
    """Its pod starts, and then no connection of it gets out, or its account may not do what it has to."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")

    def no(*args):
        raise ApiError(403, 'statefulsets.apps "db" is forbidden')

    cluster.batch._kubectl = no
    with pytest.raises(Refused, match="it failed there: .*is forbidden.*and the fix still waits"):
        approve(ref, r)
    assert left_over(cluster) == [] and mark(cluster, "statefulset/db") is None


def test_the_timer_fits_the_namespace_and_nobody_can_rewrite_what_it_puts_back(monkeypatch):
    """A pod template may hold a password: its copy goes into a Secret, where this account may make one."""
    from .test_parts import over_http

    obj = stateful_set("db", 5)
    obj["spec"]["template"]["spec"]["tolerations"] = [{"key": "only", "operator": "Equal", "value": "databases", "effect": "NoSchedule"}]
    for forbidden, kind in ((set(), "secret"), ({"secret"}, "configmap")):
        ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=env_level, nodes=NODES)
        over_http(monkeypatch, ref, cluster)
        cluster.forbidden |= forbidden
        r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
        assert approve(ref, r)["verdict"]["part"]["state"] == "held"
        files = [o for (k, _, _), o in cluster.objects.items() if k in ("secret", "configmap")]
        assert [o["kind"].lower() for o in files] == [kind] and files[0]["immutable"] is True
        pods = [o["spec"]["jobTemplate"]["spec"]["template"]["spec"] for (k, _, _), o in cluster.objects.items() if k == "cronjob"]
        assert len(pods) == 6 and all(p["tolerations"] == obj["spec"]["template"]["spec"]["tolerations"] for p in pods)  # the guard, too
        assert cluster.batch.fire(jobs_of(cluster)["back"]) is None and mark(cluster, "statefulset/db") is None


# ── a mark that is left, and a clock that is left ────────────────────────────

def test_the_mark_says_whose_test_it_is_and_until_when():
    text = mark_text("fc_1", 1, 5, 1_790_000_000)
    assert text == "fc_1: Sniffdog tests a change on 1 of its 5 pods, until 2026-09-21 14:13 UTC at the latest"
    assert read_mark(text) == ("fc_1", 1_790_000_000 - 20) and read_mark("fc_2: something else") == ("fc_2", 0.0)


@pytest.mark.parametrize("over", [True, False])
def test_the_mark_of_another_computers_test(over, monkeypatch):
    """This one knows nothing about that test but what the mark says: until when it may take."""
    from backend.harness import part_loop

    ref, agent, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    the(cluster, "statefulset/db")["metadata"].setdefault("annotations", {})[MARK] = mark_text("fc_else", 1, 5, 1_790_000_000)
    monkeypatch.setattr(part_loop.time, "time", lambda: 1_790_000_000 + (60 if over else -600))
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    if over:
        assert r["status"] == "awaiting_approval" and mark(cluster, "statefulset/db") is None
    else:
        said = ref.view(r["submission_id"])["sentence"]
        assert "another test still holds a change on some of its pods" in said and "until 2026-09-21 14:13 UTC" in said
        assert mark(cluster, "statefulset/db")


@pytest.mark.parametrize("name,obj", KINDS)
def test_the_program_dies_right_after_it_has_set_the_clock(name, obj):
    class Gone(BaseException):
        pass

    ref, cluster, _, r = start(obj, name)
    was, arm, settle = spec_of(cluster, name), ref.harness.executor.arm_part, ref.harness._settle

    async def armed(*args):
        await arm(*args)
        raise Gone

    async def killed(*args):
        raise Gone

    ref.harness.executor.arm_part, ref.harness._settle = armed, killed
    with pytest.raises(Gone):
        approve(ref, r)
    assert "cronjob" in left_over(cluster) and spec_of(cluster, name) == was
    ref.harness._settle = settle
    run(ref.harness.recover_inflight())
    assert left_over(cluster) == [] and spec_of(cluster, name) == was
    detail = ref.harness.memory.get_attempt(r["contract_id"]).detail["detail"]
    assert "nothing was changed yet" in detail and "canary" not in detail.split(";")[1], detail


@pytest.mark.parametrize("name,obj", KINDS)
def test_an_answer_that_got_lost_is_not_taken_for_somebody_else(name, obj):
    """The write that begins the test arrives, and the connection breaks before the answer does."""
    ref, cluster, _, r = start(obj, name)
    ex, lost = ref.harness.executor, []
    raw = ex._raw

    async def flaky(namespace, target, ops=None, **kw):
        out = await raw(namespace, target, ops, **kw)
        if ops and not kw.get("dry_run") and not lost and any(o["op"] == "add" and MARK.split("/")[1] in o["path"] for o in ops):
            lost.append(True)
            raise ConnectionError("the connection was closed")
        return out

    ex._raw = flaky
    assert approve(ref, r)["outcome"] == "confirmed" and lost


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("silent", [40, 4000])
def test_a_cluster_that_does_not_answer_for_a_while(name, obj, silent):
    """Putting back is tried again for some minutes. After that the timer in the cluster has to do it, and that is said."""
    ref, cluster, _, r = start(obj, name, level=lambda pod, age: 150.0)
    was, old, ex, clock = spec_of(cluster, name), versions(cluster, name), ref.harness.executor, ref.harness._clock
    call, put, began = ex._call, ex.put_part_back, []

    async def away(fn, *args, **kw):
        if began and clock() - began[0] < silent:
            raise ConnectionError("no route to host")
        return await call(fn, *args, **kw)

    async def putting(*args):
        began.append(clock())  # from the first try on
        return await put(*args)

    ex._call, ex.put_part_back = away, putting
    done = approve(ref, r)
    if silent == 40:
        assert done["verdict"]["words"] == "not proven" and "NOT UNDONE" not in done["detail"]
    else:
        assert "the timer in the cluster tries it too when its time is up" in done["verdict"]["sentence"], done["verdict"]["sentence"]
        assert spec_of(cluster, name) != was and cluster.batch.fire(jobs_of(cluster)["back"]) is None
    later(ref, 300)
    if "free" in jobs_of(cluster):
        cluster.batch.fire(jobs_of(cluster)["free"])
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []


# ── the jobs in the cluster, when nobody is there any more ───────────────────

@pytest.mark.parametrize("name,obj", KINDS)
def test_each_job_knows_what_is_its_to_do(name, obj):
    """Whatever the state, one of them puts it right and the others leave it alone, however late or often they run."""
    field = "strategy" if name == "mailer" else "updateStrategy"

    def left(change=lambda spec, was: spec):
        ref, cluster, _, r = start(obj, name)
        was = spec_of(cluster, name)
        abandoned(ref, r, 100)
        put_spec(cluster, name, change(spec_of(cluster, name), was))
        return ref, cluster, was, jobs_of(cluster), lambda job: cluster.batch.fire(jobs_of(cluster)[job])

    ours, theirs = "it still has the change", copy.deepcopy(dict(KINDS)[name]["spec"]["template"])
    theirs["spec"]["containers"][0]["image"] = "shop/theirs:9"

    # the change and the hold: only "back" has anything to do
    ref, cluster, was, jobs, fire = left()
    before = spec_of(cluster, name)
    assert ours in fire("lift") and ours in fire("rest") and spec_of(cluster, name) == before
    assert fire("back") is None and spec_of(cluster, name) == was and mark(cluster, name) is None

    # the change, and somebody has taken the hold off: the version goes back, and their strategy stays
    ref, cluster, was, jobs, fire = left(lambda spec, was: {**spec, field: was[field]})
    assert ours in fire("lift") and ours in fire("rest")
    assert "does not hold it any more" in fire("back") and spec_of(cluster, name)["template"] == was["template"]
    assert "does not hold it any more" in fire("lift") and fire("rest") is None
    assert spec_of(cluster, name) == was and mark(cluster, name) is None

    # another version, and our hold on it: the version stays
    ref, cluster, was, jobs, fire = left(lambda spec, was: {**spec, "template": theirs})
    assert "test failed" in fire("back") and "the test still holds it" in fire("rest")
    assert fire("lift") is None and spec_of(cluster, name) == {**was, "template": theirs} and mark(cluster, name) is None

    # another version and another strategy, and a pause may be left, as after "kubectl apply" of a file that says nothing of it
    ref, cluster, was, jobs, fire = left(lambda spec, was: {**spec, "template": theirs, field: was[field]})
    assert "test failed" in fire("back") and "does not hold it any more" in fire("lift")
    assert fire("rest") is None and spec_of(cluster, name) == {**was, "template": theirs} and mark(cluster, name) is None
    later(ref, 300)
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()} == {"shop/theirs:9"}


@pytest.mark.parametrize("name,obj", KINDS)
def test_the_last_job_takes_everything_away_whatever_has_become_of_the_workload(name, obj):
    ref, cluster, _, r = start(obj, name)
    abandoned(ref, r, 100)
    cluster.delete(*kinds.split(name), "shop")
    jobs = jobs_of(cluster)
    assert all(cluster.batch.fire(jobs[j]) for j in ("back", "lift", "rest")) and "role" in left_over(cluster)  # none has anything to do
    assert cluster.batch.fire(jobs["end"]) is None and left_over(cluster) == []


# ── without a person ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
def test_nobody_but_a_person_starts_a_test_on_a_workloads_own_pods(name, obj):
    """However often this kind of fix has worked, and whoever proposed it: without a person only a test on copies may start."""
    from backend.harness.memory import ClassStats

    from .test_parts import our_own_fix

    ref, cluster, _, _ = start(obj, name)
    ref.harness.memory.class_stats = lambda fix_class: ClassStats(fix_class, 20, 20, 0, 0.99)
    ref.harness.autonomy = AutonomyPolicy(max_level="canary_auto")
    contract = our_own_fix(ref, name, risk="low")
    cluster.writes.clear()
    report = run(ref.harness.execute(contract.id))
    assert report.status == "awaiting_approval" and cluster.writes == [] and left_over(cluster) == []
    assert "without a person only a test on copies may start" in " ".join(report.reasons), report.reasons


# ── two clocks ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ahead", [0.0, 1800.0, -1800.0])
def test_the_jobs_in_the_cluster_go_by_its_own_clock(connected, ahead):  # noqa: F811
    """By a laptop that is half an hour behind, the timer's minute would be over there already: it would come again in a year."""
    import asyncio
    import datetime as dt
    import time

    from backend.harness import parts
    from sniffdog import kit

    connected.ahead = ahead
    kit.forget()
    ex, sts = kit.executor(kit.kube(quiet=True)), copy.deepcopy(stateful_set("db", 3))
    template = sts["spec"]["template"]
    record = {"kind": "statefulset", "name": "db", "uid": "u-1", "timer": "ch_0123456789", "mark": "test", "selector": "app=db", "revision": "r1",
              "plan": {"of": 3, "size": 1, "beside": 1, "changed": ["db-2"], "unchanged": ["db-1"], "stays": True},
              "was": {"template": template, "fields": parts.fields_before("statefulset", sts)},
              "now": {"template": {**template, "x": 1}, "fields": parts.held_fields("statefulset", sts)},
              "born": {}, "steps": ["changed", "beside"], "pods": {"changed": [], "beside": []}, "patience": 330.0}

    def due(name):
        minute, hour, day, month, _ = connected.objects[("batch/v1", "cronjobs")][("shop", name)]["spec"]["schedule"].split()
        there = dt.datetime.fromtimestamp(time.time() + ahead, dt.timezone.utc)
        return (dt.datetime(there.year + (int(month) < there.month), int(month), int(day), int(hour), int(minute), tzinfo=dt.timezone.utc)
                - there).total_seconds()

    async def go():
        armed, why = await ex.arm_part("shop", record, time.time() + 600)
        assert armed, why
        return [due(name) for name in parts.timer_jobs(record)], await ex.guard_part("shop", record, 7, 3600.0)

    first, _ = asyncio.run(go())
    assert sorted(first)[0] == pytest.approx(600 + 30, abs=95) and max(first) < 600 + parts.END_AFTER + 125, first
    assert -5 < due(parts.guard_name(record)) < 125


def test_a_laptop_that_is_ahead_does_not_take_a_young_pod_for_an_old_one():
    ref, agent, cluster, metrics = rig(stateful_set("db", 1), level=env_level, warm_up=6000.0)
    metrics.warm, told, where = 300.0, [], {"namespace": "shop", "deployment": "statefulset/db"}
    r = run(ref.submit(small_cache(workload=where, change=[{"container": "app", "env": {"LOG": "1"}}]), agent))
    run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    cluster.clock.t += 15.0
    here = ref.harness._wall
    ref.harness._wall = lambda: here() + 1800  # what this machine thinks the time is

    async def there(at=None):
        return (ref.harness._wall() if at is None else at) - 1800

    ref.harness.executor.cluster_time = there
    r = run(ref.submit(small_cache(workload=where), agent))
    ref.harness.subscribe(told.append)
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert [e["type"] for e in told].count("settling") == 1 and done["verdict"]["words"] == "improved", done


# ── only what was looked at is written over ──────────────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
def test_a_workload_whose_status_never_rests_is_put_back_all_the_same(name, obj):
    """Its pods come and go, so its version is another one at every write. That is no reason not to put it back."""
    ref, cluster, _, r = start(obj, name)
    was, old, patch, refused = spec_of(cluster, name), versions(cluster, name), cluster.patch, []

    def restless(kind, plain, ns, body, dry_run=None):
        if kind == kinds.split(name)[0] and not dry_run:
            meta = the(cluster, name)["metadata"]
            meta["resourceVersion"] = str(int(meta.get("resourceVersion") or 0) + 1)  # something else has just written its status
        try:
            return patch(kind, plain, ns, body, dry_run)
        except ApiError as exc:
            refused.append(str(exc))
            raise

    cluster.patch = restless
    assert approve(ref, r)["outcome"] == "confirmed"
    run(ref.reject(r["submission_id"], "not now", by="alice"))
    assert refused == [] and spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []


def test_an_owner_who_changes_how_pods_are_replaced_before_it_begins_is_not_written_over():
    """A DaemonSet's unchanged pods restart first. Until the change is written, minutes may have gone by."""
    ref, cluster, _, r = start(daemon_set("agent"), "daemonset/agent")
    theirs = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 3, "maxSurge": 0}}
    interfere(ref, 6, lambda: put_spec(cluster, "daemonset/agent", {**spec_of(cluster, "daemonset/agent"), "updateStrategy": theirs}))
    done = approve(ref, r)
    assert "was changed by someone else in the meantime" in done["detail"], done["detail"]
    later(ref, 60)
    assert spec_of(cluster, "daemonset/agent")["updateStrategy"] == theirs and mark(cluster, "daemonset/agent") is None
    assert len(set(versions(cluster, "daemonset/agent"))) == 1 and left_over(cluster) == []
