"""A change on a part of a workload's own pods first: which pods, what a person is told, what is proven, and that everything
goes back, whatever happens in between."""

import asyncio
import copy
import json
import re
import time

import pytest

from backend.harness import FixHarness, kinds, undo
from backend.harness.causal import CausalConfig
from backend.harness.parts import MARK, NoPart, plan
from backend.harness.referee import Refused
from sniffdog.mcp import next_step

from .kube_controllers import ROLLS, Readings, daemon_set, ready, stateful_set, worker
from .kube_fakes import ApiError
from .test_kinds import env_level, executor, rig, run, small_cache

KINDS = [("statefulset/db", stateful_set("db", 5)), ("daemonset/agent", daemon_set("agent")), ("mailer", worker("mailer", 6))]
HELD = [KINDS[0], KINDS[2]]  # what may wait to be shipped; a DaemonSet may not: its next new pod would get the change too
NODES = [f"node-{i}" for i in range(7)]


def start(obj, name, level=env_level, nodes=NODES, **submission):
    ref, agent, cluster, metrics = rig(copy.deepcopy(obj), level=level, nodes=nodes)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}, **submission), agent))
    return ref, cluster, metrics, r


def approve(ref, r):
    return run(ref.approve(r["submission_id"], by="alice", changes_production=True))


def spec_of(cluster, name):
    return copy.deepcopy(cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))]["spec"])


def later(ref, seconds):
    ref.harness._clock.__self__.t += seconds


def left_over(cluster):
    """What a test leaves in the cluster beside the workloads."""
    return sorted(k[0] for k in cluster.objects if k[0] in ("cronjob", "job", "role", "rolebinding", "serviceaccount", "configmap", "secret"))


def versions(cluster, name):
    label = kinds.REVISION_LABEL[kinds.split(name)[0]]
    return sorted(p["metadata"]["labels"][label] for p in cluster.pods_of(name).values())


# ── which pods ───────────────────────────────────────────────────────────────

def _pods(name, n, up=True, node=lambda i: f"node-{i}"):
    return [{"metadata": {"name": f"{name}-{i}", "labels": {ROLLS: "v1"}}, "spec": {"nodeName": node(i)},
             "status": {"conditions": [{"type": "Ready", "status": "True" if up else "False"}]}} for i in range(n)]


def _settled(obj, n):
    obj = copy.deepcopy(obj)
    obj["status"] = {"observedGeneration": 1, "replicas": n, "readyReplicas": n, "updatedReplicas": n, "availableReplicas": n,
                     "currentRevision": "v1", "updateRevision": "v1", "desiredNumberScheduled": n, "currentNumberScheduled": n,
                     "numberReady": n, "numberAvailable": n, "updatedNumberScheduled": n}
    return obj


@pytest.mark.parametrize("n,wanted,size,beside", [(2, 1, 1, 1), (3, 5, 1, 2), (5, 5, 1, 2), (6, 2, 2, 2), (6, 1, 1, 2), (9, 5, 3, 3),
                                                  (30, 5, 5, 5)])
def test_as_many_pods_as_the_claim_needs_and_never_more_than_a_third(n, wanted, size, beside):
    p = plan("statefulset", _settled(stateful_set("db", n), n), _pods("db", n), None, wanted)
    assert (p.of, p.size, p.beside) == (n, size, beside) and p.size <= max(1, n // 3)
    # the last ones get the change, the ones before them restart, and the first pod is touched last of all
    assert p.changed == [f"db-{i}" for i in range(n - 1, n - 1 - size, -1)]
    assert p.unchanged == [f"db-{i}" for i in range(n - 1 - size, n - 1 - size - beside, -1)]


def test_a_part_that_would_say_nothing_is_not_tried():
    one = _settled(stateful_set("db", 1), 1)
    for obj, pods, why in ((one, _pods("db", 1), "single pod"),
                           (_settled(stateful_set("db", 3), 3), _pods("db", 3, up=False), "only 0 of its 3 pods are ready"),
                           ({**one, "spec": {**one["spec"], "replicas": 3}}, _pods("db", 3), "another rollout of it is not finished")):
        with pytest.raises(NoPart, match=why):
            plan("statefulset", obj, pods, None, 1)
    apart = _settled(worker("mailer", 3, strategy={"type": "Recreate"}), 3)
    with pytest.raises(NoPart, match="two versions of it must not run side by side"):
        plan("deployment", apart, _pods("mailer", 3), None, 1)
    apart = _settled(stateful_set("db", 3), 3)  # and what a StatefulSet can say too since Kubernetes 1.38
    apart["spec"]["updateStrategy"] = {"type": "Recreate"}
    with pytest.raises(NoPart, match="two versions of it must not run side by side"):
        plan("statefulset", apart, _pods("db", 3), None, 1)


def test_the_nodes_of_a_part_are_not_all_of_one_kind():
    def node(name, size, **labels):
        return {"metadata": {"name": name, "labels": {"node.kubernetes.io/instance-type": size, **labels}}}

    nodes = [node(f"node-{i}", "small" if i < 6 else "big") for i in range(9)] + [
        node("master", "small", **{"node-role.kubernetes.io/control-plane": ""})]
    pods = _pods("agent", 9) + _pods("agent-m", 1, node=lambda i: "master")
    p = plan("daemonset", _settled(daemon_set(), 10), pods, nodes, 2)
    kind = {n["metadata"]["name"]: n["metadata"]["labels"]["node.kubernetes.io/instance-type"] for n in nodes}
    assert sorted(kind[n] for n in p.changed) == sorted(kind[n] for n in p.unchanged) == ["big", "small"]
    assert "master" not in p.changed + p.unchanged and not set(p.changed) & set(p.unchanged)
    assert plan("daemonset", _settled(daemon_set(), 10), pods, None, 2).size == 2  # nodes that can't be read: any will do


# ── what a person is told, and has to agree to ───────────────────────────────

@pytest.mark.parametrize("name,obj", KINDS)
def test_the_yes_is_to_what_happens_and_nothing_happens_before_it(name, obj):
    ref, cluster, _, r = start(obj, name)
    assert r["status"] == "awaiting_approval" and r["verification"] == "part" and r["tested_on_copy"] is False
    said = ref.view(r["submission_id"])["sentence"]
    p = r["part"]
    assert f"This changes {p['size']} of the {p['of']} pods of {kinds.where('shop', name)} itself" in said
    assert f"The other {p['of'] - p['size']} keep their version" in said and "Nothing has been changed" in said and "copy" not in said
    assert not cluster.writes and left_over(cluster) == []
    with pytest.raises(Refused, match="changes production itself"):
        run(ref.approve(r["submission_id"], by="alice"))
    assert not cluster.writes and ref.view(r["submission_id"])["outcome"] == "awaiting_approval"


@pytest.mark.parametrize("name,obj", KINDS)
def test_a_change_that_helps_is_proven_held_and_shipped(name, obj):
    ref, cluster, _, r = start(obj, name)
    was, size, of = spec_of(cluster, name), r["part"]["size"], r["part"]["of"]
    old = versions(cluster, name)[0]
    most_away, most_pods = [0], [0]
    tick = ref.harness._sleep

    async def watched(seconds):
        await tick(seconds)
        pods = cluster.pods_of(name)
        most_away[0], most_pods[0] = max(most_away[0], of - sum(map(ready, pods.values()))), max(most_pods[0], len(pods))

    ref.harness._sleep = watched
    done = approve(ref, r)
    assert (done["outcome"], done["evidence"], done["tested_on_copy"], done["production_touched"]) == ("confirmed", "causal", False, True), done
    view = done["verdict"]
    assert view["words"] == "proven" and f"Proven on {size} of {of} pods: memory fell" in view["sentence"] and view["on_copy"] is False
    assert most_away[0] <= 1 and most_pods[0] <= of + (name == "mailer")  # never two at once, whatever it is
    if name == "daemonset/agent":
        assert view["part"]["state"] == "back" and view["put_back"] is True, view
        assert "Its pods are back as they were" in next_step(view) and next_step(view).endswith("declines it.")
        assert set(versions(cluster, name)) == {old} and left_over(cluster) == []
        cluster.add("node", {"metadata": {"name": "node-7", "namespace": "", "labels": {"kubernetes.io/hostname": "node-7"}}})
        later(ref, 600)
        assert versions(cluster, name) == [old] * 8  # a node that joins later gets what all the others run
        of = 8
    else:
        assert "ship it and the other" in view["sentence"] and view["part"]["state"] == "held" and view["put_back"] is False
        assert f"{size} of the {of} pods run the change for now" in next_step(view) and next_step(view).endswith("puts it back.")
        assert sum(v != old for v in versions(cluster, name)) == size  # and not one more, however long it is held
        later(ref, 1800)
        assert sum(v != old for v in versions(cluster, name)) == size and all(ready(p) for p in cluster.pods_of(name).values())

    shipped = run(ref.promote(r["submission_id"], approved_by="alice"))
    assert shipped["promotion"] == "applied", shipped
    later(ref, 100)
    now = spec_of(cluster, name)
    assert old not in versions(cluster, name) and len(versions(cluster, name)) == of
    assert {k: v for k, v in now.items() if k != "template"} == {k: v for k, v in was.items() if k != "template"}  # the hold is off
    assert MARK not in cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))]["metadata"]["annotations"]
    assert left_over(cluster) == [] and "all of them run it" in shipped["verdict"]["sentence"]
    assert "Resolved" not in shipped["verdict"]["sentence"].replace("Not shown to be resolved", "")  # nothing was visibly broken


@pytest.mark.parametrize("name,obj", KINDS)
def test_a_change_that_does_nothing_goes_back(name, obj):
    ref, cluster, _, r = start(obj, name, level=lambda pod, age: 150.0)
    was, old = spec_of(cluster, name), versions(cluster, name)
    done = approve(ref, r)
    view = done["verdict"]
    assert done["outcome"] == "refuted" and view["words"] == "not proven" and view["put_back"] is True, done
    assert "back as" in view["sentence"] and "copy" not in view["sentence"]
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []
    assert all(ready(p) for p in cluster.pods_of(name).values())  # it said so when they were, not before


@pytest.mark.parametrize("name,obj", KINDS)
def test_a_change_that_breaks_the_pods_ends_at_once_and_touches_no_other(name, obj):
    ref, cluster, _, r = start(obj, name, change=[{"container": "app", "image": "shop/broken:3"}])
    cluster.why_broken = lambda spec: "CrashLoopBackOff" if "broken" in spec["containers"][0]["image"] else None
    was, old, began = spec_of(cluster, name), versions(cluster, name), ref.harness._clock()
    done = approve(ref, r)
    assert done["outcome"] == "inconclusive" and "with the change, is in CrashLoopBackOff" in done["detail"], done
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []
    assert all(ready(p) for p in cluster.pods_of(name).values()) and ref.harness._clock() - began < 300
    if name == "statefulset/db":  # the changed pod was replaced, and none restarted for a comparison that never came
        assert {n for kind, n, body in cluster.writes if kind == "pod"} == {"db-4"}


def test_pods_that_break_later_are_harm():
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    cluster.why_not = lambda pod: "CrashLoopBackOff" if (
        {"name": "CACHE", "value": "small"} in pod["spec"]["containers"][0]["env"]
        and cluster.at - cluster.when[pod["metadata"]["uid"]]["born"] > 90) else None
    done = approve(ref, r)
    assert done["outcome"] == "aborted" and "db-4 is in CrashLoopBackOff since it has the change" in done["detail"], done
    assert "Made things worse" in done["verdict"]["sentence"] and len(set(versions(cluster, "statefulset/db"))) == 1


def test_one_pod_against_one_can_improve_but_never_prove():
    ref, cluster, _, r = start(stateful_set("db", 2), "statefulset/db")
    assert (r["part"]["size"], r["part"]["beside"]) == (1, 1) and "never prove it" in ref.view(r["submission_id"])["sentence"]
    done = approve(ref, r)
    view = done["verdict"]
    assert (done["outcome"], done["evidence"], view["words"]) == ("confirmed", "canary", "improved"), done
    assert "Improved on 1 of 2 pods" in view["sentence"] and "not proof" in view["sentence"] and view["compared"] is False
    assert "ship it and the other one follows, or it goes back by itself" in view["sentence"], view["sentence"]
    assert run(ref.promote(r["submission_id"], approved_by="alice"))["promotion"] == "applied"
    card = ref.scorecard()["agent:bits"]
    assert card["proven"] == 0 and card["trials"] == 0  # an improvement is no proof on anybody's card


def test_a_leader_that_moved_proves_nothing():
    """The changed pod led before the test. Restarting it handed the work to a pod that is not part of the comparison."""
    lead = {"pod": "db-4"}

    def level(pod, age):
        return 150.0 * (2.5 if pod["metadata"]["name"] == lead["pod"] else 1.0)

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db", level=level)
    original = ref.harness.executor._begin

    async def begin(*args):
        lead["pod"] = "db-0"
        return await original(*args)

    ref.harness.executor._begin = begin
    done = approve(ref, r)
    assert done["outcome"] == "inconclusive" and "not better than on the pods beside it" in done["detail"], done
    assert done["verdict"]["words"] == "couldn't tell" and len(set(versions(cluster, "statefulset/db"))) == 1


# ── what may come in between ─────────────────────────────────────────────────

def interfere(ref, when, what):
    """Do something at the first look after ``when`` seconds."""
    tick, done, began = ref.harness._sleep, [], ref.harness._clock()

    async def sleep(seconds):
        await tick(seconds)
        if not done and ref.harness._clock() - began >= when:
            done.append(True)
            what()

    ref.harness._sleep = sleep


@pytest.mark.parametrize("name,obj", KINDS)
def test_somebody_elses_version_is_never_written_over(name, obj):
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    interfere(ref, 70, lambda: deploy(cluster, name))
    done = approve(ref, r)
    assert done["outcome"] == "inconclusive" and "was changed by something else while the test ran" in done["detail"], done
    now = spec_of(cluster, name)
    assert now["template"]["spec"]["containers"][0]["image"] == "shop/theirs:9"
    assert {k: v for k, v in now.items() if k != "template"} == {k: v for k, v in was.items() if k != "template"}
    later(ref, 200)
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()} == {"shop/theirs:9"}  # all of them get it


def test_workers_take_the_change_one_after_the_other_and_only_while_their_budget_lets_one_go():
    """A rollout never asks a PodDisruptionBudget. So the part of a Deployment grows by one pod, whenever the budget has one to give."""
    ref, agent, cluster, _ = rig(worker("mailer", 12), level=env_level, nodes=NODES)
    budget = cluster.add("poddisruptionbudget", {"metadata": {"name": "mailer"}, "spec": {
        "maxUnavailable": 2, "selector": {"matchLabels": {"app": "mailer"}}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    assert r["part"]["size"] == 2, r["part"]
    old, away, changed = versions(cluster, "mailer")[0], [], []
    tick, clock = ref.harness._sleep, ref.harness._clock
    began = clock()

    async def sleep(seconds):
        await tick(seconds)
        away.append(12 - sum(ready(p) for p in cluster.pods_of("mailer").values()))
        changed.append((clock() - began, sum(v != old for v in versions(cluster, "mailer"))))

    ref.harness._sleep = sleep
    interfere(ref, 8, lambda: budget["spec"].update(maxUnavailable=0))  # none may go for a while
    interfere(ref, 120, lambda: budget["spec"].update(maxUnavailable=2))
    assert approve(ref, r)["outcome"] == "confirmed" and max(away) == 1, (max(away), changed)
    assert max(n for t, n in changed if t < 120) == 1 and max(n for _, n in changed) == 2, changed


FAST = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 3, "maxSurge": 0}}


@pytest.mark.parametrize("name,obj,budget,size", [
    ("mailer", worker("mailer", 12), None, 2),
    ("mailer", worker("mailer", 12), {"maxUnavailable": 1}, 1),
    ("mailer", worker("mailer", 12), {"maxUnavailable": 2}, 2),
    ("daemonset/agent", daemon_set("agent", updateStrategy=FAST), {"minAvailable": 6}, 1),
    ("daemonset/agent", daemon_set("agent"), {"minAvailable": 6}, 2),  # its owner replaces one after the other
    ("statefulset/db", stateful_set("db", 9), {"maxUnavailable": 1}, 3)])
@pytest.mark.parametrize("here", [True, False])
def test_no_more_pods_get_the_change_than_may_be_away_when_they_go_back(name, obj, budget, size, here):
    """They go back all at once where their owner's rollouts do that. No rollout asks a budget, so it has to be thought of before."""
    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=lambda pod, age: 150.0, nodes=NODES)
    if budget:
        cluster.add("poddisruptionbudget", {"metadata": {"name": "b"}, "spec": {
            **budget, "selector": {"matchLabels": {"app": kinds.plain(name)}}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    assert r["status"] == "awaiting_approval" and r["part"]["size"] == size, r
    of, most, tick = len(cluster.pods_of(name)), [0], ref.harness._sleep

    async def sleep(seconds):
        await tick(seconds)
        most[0] = max(most[0], of - sum(map(ready, cluster.pods_of(name).values())))

    ref.harness._sleep = sleep
    if here:
        assert approve(ref, r)["verdict"]["words"] == "not proven"
    else:
        abandoned(ref, r, 60)
        assert cluster.batch.fire(jobs_of(cluster)["back"]) is None
        later(ref, 200)
    allowed = (budget or {}).get("maxUnavailable", 1) if budget else size
    assert 1 <= most[0] <= allowed, most


def test_a_budget_that_has_become_smaller_since_the_yes():
    ref, agent, cluster, _ = rig(worker("mailer", 12), level=env_level, nodes=NODES)
    budget = cluster.add("poddisruptionbudget", {"metadata": {"name": "b"}, "spec": {
        "maxUnavailable": 2, "selector": {"matchLabels": {"app": "mailer"}}}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    budget["spec"]["maxUnavailable"], was = 1, spec_of(cluster, "mailer")
    done = approve(ref, r)
    assert "PodDisruptionBudget b lets fewer of its pods go at once now than when this was approved" in done["detail"], done["detail"]
    assert spec_of(cluster, "mailer") == was and left_over(cluster) == []


def test_without_the_right_to_evict_there_is_no_test():
    """An eviction is what a PodDisruptionBudget can turn down. Who may only delete pods would never ask it."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    was = spec_of(cluster, "statefulset/db")

    def no(*args):
        raise ApiError(403, "pods/eviction is forbidden")

    cluster.core.create_namespaced_pod_eviction = no
    deleted, delete = [], cluster.core.delete_namespaced_pod
    cluster.core.delete_namespaced_pod = lambda name, ns, *a, **k: (deleted.append(name), delete(name, ns, *a, **k))[1]
    done = approve(ref, r)
    assert "may not evict pods in shop" in done["detail"], done
    later(ref, 60)
    assert deleted == [] and spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []


def test_a_disruption_budget_is_asked_every_time():
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    budget = cluster.add("poddisruptionbudget", {"metadata": {"name": "db"}, "spec": {
        "minAvailable": 4, "selector": {"matchLabels": {"app": "db"}}}})
    refused = []
    evict = cluster.core.create_namespaced_pod_eviction

    def counted(name, ns, body):
        try:
            evict(name, ns, body)
        except ApiError as exc:
            refused.append((name, exc.status))
            raise

    cluster.core.create_namespaced_pod_eviction = counted
    interfere(ref, 5, lambda: budget["spec"].update(minAvailable=5))  # none may go for a while
    interfere(ref, 90, lambda: budget["spec"].update(minAvailable=4))
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and refused and {status for _, status in refused} == {429}


def test_an_interrupted_test_goes_back(tmp_path):
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    was, old = spec_of(cluster, "statefulset/db"), versions(cluster, "statefulset/db")

    async def stopped():
        test = asyncio.ensure_future(ref.approve(r["submission_id"], by="alice", changes_production=True))
        interfere(ref, 60, test.cancel)  # Ctrl-C
        with pytest.raises(asyncio.CancelledError):
            await test

    run(stopped())
    assert spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []
    assert versions(cluster, "statefulset/db") == old


@pytest.mark.parametrize("name,obj", KINDS)
@pytest.mark.parametrize("when", [1, 20, 100])
def test_another_process_finds_what_a_dead_one_left(tmp_path, name, obj, when):
    ref, cluster, metrics, r = start(obj, name)
    path = str(tmp_path / "steps.sqlite3")
    was, old, h = spec_of(cluster, name), versions(cluster, name), ref.harness
    h._checkpoint_path = path

    class Dead(BaseException):
        pass

    def die():
        raise Dead

    interfere(ref, when, die)

    async def killed(*args):
        raise Dead

    h._settle = killed  # nothing cleans up in a process that is gone
    with pytest.raises(Dead):
        approve(ref, r)

    async def restart():
        fresh = FixHarness(h.memory, [], metrics, executor(cluster), poll_interval=5.0, clock=h._clock, sleep=h._clock.__self__.sleep,
                           causal=CausalConfig(), checkpoint_path=path)
        try:
            return await fresh.recover_inflight()
        finally:
            await fresh.aclose()

    assert run(restart()) == [r["contract_id"]]
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []
    assert all(ready(p) for p in cluster.pods_of(name).values())


# ── this machine is gone for good: the clock in the cluster ──────────────────

def abandoned(ref, r, when):
    """The test runs for a while, and then nobody is there any more."""
    class Gone(BaseException):
        pass

    def go():
        raise Gone

    interfere(ref, when, go)

    async def killed(*args):
        raise Gone

    ref.harness._settle = killed
    with pytest.raises(Gone):
        approve(ref, r)


def jobs_of(cluster):
    return {k[2].rsplit("-", 1)[1]: k[2] for k in cluster.objects if k[0] == "cronjob"}


@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("name,obj", KINDS)
def test_the_cluster_puts_it_back_without_us(name, obj, broken):
    ref, cluster, _, r = start(obj, name)
    if broken:
        cluster.why_broken = lambda spec: "CrashLoopBackOff" if {"name": "CACHE", "value": "small"} in spec["containers"][0]["env"] else None
    was, old = spec_of(cluster, name), versions(cluster, name)
    abandoned(ref, r, 100 if not broken else 40 if name == "daemonset/agent" else 20)  # its others restart first
    assert versions(cluster, name) != old
    jobs = jobs_of(cluster)
    assert set(jobs) == {"end", "back", "lift", "rest"} | ({"free"} if name == "statefulset/db" else set())
    assert cluster.batch.fire(jobs["back"]) is None
    assert set(jobs_of(cluster)) == ({"free", "end"} if name == "statefulset/db" else set())  # the others are not needed any more
    later(ref, 240)
    if name == "statefulset/db":
        free = cluster.objects[("cronjob", "shop", jobs["free"])]
        assert free["spec"]["suspend"] is False
        waits = [n for n, p in cluster.pods_of(name).items() if not ready(p)]
        assert waits == (["db-4"] if broken else [])  # Kubernetes alone would wait for the broken pod forever
        assert cluster.batch.fire(jobs["free"]) is None
    later(ref, 60)
    assert spec_of(cluster, name) == was and versions(cluster, name) == old
    assert left_over(cluster) == []  # its account, its role and its files went with it
    assert all(ready(p) for p in cluster.pods_of(name).values())


def test_the_cluster_takes_several_pods_back_one_at_a_time():
    """Nine pods that start slowly, two of them with the change. The job that frees a stuck set comes while it is on its way."""
    from .test_undo_stuck_set import one_at_a_time

    ref, cluster, _, r = start(stateful_set("db", 9), "statefulset/db", nodes=[f"node-{i}" for i in range(9)])
    assert r["part"]["size"] >= 2, r["part"]
    was, old = spec_of(cluster, "statefulset/db"), versions(cluster, "statefulset/db")
    abandoned(ref, r, 150)
    changed = sorted(n for n, p in cluster.pods_of("statefulset/db").items() if p["metadata"]["labels"][ROLLS] not in old)
    assert len(changed) == r["part"]["size"], changed
    cluster.starts_in = 200.0
    deleted, jobs = one_at_a_time(cluster, "statefulset/db"), jobs_of(cluster)
    assert cluster.batch.fire(jobs["back"]) is None
    later(ref, 30)  # the first of them has been taken away, and is far from ready
    assert deleted == [max(changed)]
    assert cluster.batch.fire(jobs["free"]) is None
    later(ref, 900)
    assert spec_of(cluster, "statefulset/db") == was and versions(cluster, "statefulset/db") == old and not jobs_of(cluster)
    assert set(deleted) == set(changed)


@pytest.mark.parametrize("name,obj", KINDS)
def test_without_us_somebody_elses_version_stays_and_the_hold_comes_off(name, obj):
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    abandoned(ref, r, 100)
    deploy(cluster, name)
    jobs = jobs_of(cluster)
    assert "test failed at /spec/template" in cluster.batch.fire(jobs["back"])  # it is not ours any more
    assert spec_of(cluster, name)["template"]["spec"]["containers"][0]["image"] == "shop/theirs:9"
    assert "the test still holds it" in cluster.batch.fire(jobs["rest"])  # not before the hold is off
    assert cluster.batch.fire(jobs["lift"]) is None and set(jobs_of(cluster)) <= {"free", "end"}
    now = spec_of(cluster, name)
    assert {k: v for k, v in now.items() if k != "template"} == {k: v for k, v in was.items() if k != "template"}
    later(ref, 200)
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()} == {"shop/theirs:9"}


def test_the_clock_may_do_no_more_than_it_has_to():
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    abandoned(ref, r, 60)
    (role,) = [o for (kind, _, _), o in cluster.objects.items() if kind == "role"]
    may = {(res, verb): rule.get("resourceNames") for rule in role["rules"] for res in rule["resources"] for verb in rule["verbs"]}
    assert may[("statefulsets", "patch")] == ["db"] and may[("pods", "delete")] == ["db-4"]
    assert not {verb for _, verb in may} & {"create", "update", "*", "deletecollection"}
    for (kind, _, _), job in cluster.objects.items():
        if kind == "cronjob":
            for c in [*job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"]]:
                assert c["securityContext"]["runAsNonRoot"] and c["securityContext"]["readOnlyRootFilesystem"]


# ── and afterwards ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("name,obj", HELD)
def test_a_no_after_the_proof_puts_it_back(name, obj):
    ref, cluster, _, r = start(obj, name)
    was, old = spec_of(cluster, name), versions(cluster, name)
    approve(ref, r)
    said = run(ref.reject(r["submission_id"], "not before the weekend", by="alice"))
    assert "back as it was" in said["put_back"], said
    assert spec_of(cluster, name) == was and versions(cluster, name) == old and left_over(cluster) == []
    view = ref.view(r["submission_id"])
    assert "Not shipped" in view["sentence"] and view["put_back"] is True


def deploy(cluster, name, image="shop/theirs:9"):
    """Somebody else rolls out a new version, from their own manifests."""
    kind, plain = kinds.split(name)
    containers = copy.deepcopy(dict(KINDS)[name]["spec"]["template"]["spec"]["containers"])
    containers[0]["image"] = image
    cluster.patch(kind, plain, "shop", {"spec": {"template": {"spec": {"containers": containers}}}})


@pytest.mark.parametrize("name,obj", HELD)
def test_nobodys_rollout_waits_for_a_part_that_only_waits_to_be_shipped(name, obj):
    ref, cluster, _, r = start(obj, name)
    was = spec_of(cluster, name)
    approve(ref, r)
    jobs = jobs_of(cluster)
    assert "timed out" in cluster.batch.fire(jobs["guard"])  # it waits, and nothing has happened
    deploy(cluster, name)
    later(ref, 120)
    images = [p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()]
    assert images.count("shop/theirs:9") < len(images)  # held up
    assert "test failed at /spec/template" in cluster.batch.fire(jobs["guard"])  # theirs is not put back
    lift = cluster.objects[("cronjob", "shop", jobs["lift"])]["spec"]
    assert lift["schedule"] == "* * * * *" and cluster.batch.fire(jobs["lift"]) is None  # and has its way a minute later
    later(ref, 200)
    now = spec_of(cluster, name)
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()} == {"shop/theirs:9"}
    assert {k: v for k, v in now.items() if k != "template"} == {k: v for k, v in was.items() if k != "template"}
    if name == "statefulset/db":
        assert cluster.batch.fire(jobs["free"]) is None  # it takes pods with the change, and there are none
        assert all(ready(p) for p in cluster.pods_of(name).values())
    assert not jobs_of(cluster) and MARK not in cluster.objects[(kinds.split(name)[0], "shop", kinds.plain(name))]["metadata"]["annotations"]
    # shipping it now is a rollout like any other, on top of their version
    assert run(ref.promote(r["submission_id"], approved_by="alice"))["promotion"] == "applied"
    later(ref, 200)
    assert {p["spec"]["containers"][0]["image"] for p in cluster.pods_of(name).values()} == {"shop/theirs:9"}


def test_a_part_goes_back_when_its_workload_is_scaled_while_it_waits():
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    old = versions(cluster, "statefulset/db")[0]
    approve(ref, r)
    cluster.patch("statefulset", "db", "shop", {"spec": {"replicas": 6}})
    assert cluster.batch.fire(jobs_of(cluster)["guard"]) is None
    later(ref, 100)
    assert versions(cluster, "statefulset/db") == [old] * 6
    assert "db-4 is back as it was" in ref.view(run(ref.reject(r["submission_id"], "no", by="alice"))["submission_id"])["sentence"]


def test_the_hold_is_only_taken_off_for_a_version_of_somebody_else():
    """The job that puts it back may be late (no room for its pod, a slow registry). Without the hold the change would
    go to all pods."""
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    abandoned(ref, r, 100)
    jobs, before = jobs_of(cluster), spec_of(cluster, "statefulset/db")
    assert "error executing template" in cluster.batch.fire(jobs["lift"])
    assert spec_of(cluster, "statefulset/db") == before and set(jobs_of(cluster)) == set(jobs)
    assert cluster.batch.fire(jobs["back"]) is None


def test_a_part_the_cluster_could_not_put_back_is_put_back_by_the_next_command(monkeypatch):
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    was = spec_of(cluster, "statefulset/db")
    approve(ref, r)
    h, sid = ref.harness, r["submission_id"]
    assert run(h.settle_held()) == [] and "ship it" in ref.view(sid)["sentence"]
    now = parts_time(monkeypatch)
    now[0] += 3600 + 60
    assert run(h.settle_held()) == [] and "was due to go back by itself at" in ref.view(sid)["sentence"]
    now[0] += 900
    ((cid, words),) = run(h.settle_held())
    assert cid == r["contract_id"] and "back as it was" in words
    assert spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []
    assert "db-4 is back as it was" in ref.view(sid)["sentence"] and run(h.settle_held()) == []


def parts_time(monkeypatch):
    """The clock on the wall, which a held part's time is told by."""
    import time

    from backend.harness import part_loop, referee

    now = [time.time()]
    for module in (part_loop, referee):
        monkeypatch.setattr(module, "time", type("Clock", (), {"time": staticmethod(lambda: now[0]), "strftime": time.strftime,
                                                               "localtime": time.localtime, "monotonic": time.monotonic}))
    return now


def test_what_an_autoscaler_may_scale_is_not_left_waiting():
    ref, agent, cluster, _ = rig(worker("mailer", 6), level=env_level)
    cluster.add("hpa", {"metadata": {"name": "mailer"}, "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "mailer"},
                                                                 "minReplicas": 2, "maxReplicas": 9}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    assert r["part"]["stays"] is False and "shipping it to all 6 is your next decision" in ref.view(r["submission_id"])["sentence"]
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back" and left_over(cluster) == [], done
    assert len(set(versions(cluster, "mailer"))) == 1


def test_only_the_nodes_that_were_agreed_to():
    ref, cluster, _, r = start(daemon_set("agent"), "daemonset/agent")
    gone = r["part"]["changed"][0]
    del cluster.objects[("node", "", gone)]
    cluster.pods = [p for p in cluster.pods if p["spec"]["nodeName"] != gone]
    cluster.add("node", {"metadata": {"name": "node-new", "namespace": "", "labels": {}}})
    later(ref, 60)
    was = spec_of(cluster, "daemonset/agent")
    done = approve(ref, r)
    assert done["outcome"] == "failed_to_apply" and f"no pod of it runs on {gone} any more" in done["detail"], done
    assert spec_of(cluster, "daemonset/agent") == was and left_over(cluster) == []


@pytest.mark.parametrize("name,obj", HELD)
def test_a_part_whose_time_was_up_can_still_be_shipped(name, obj):
    ref, cluster, _, r = start(obj, name)
    approve(ref, r)
    jobs = jobs_of(cluster)
    assert cluster.batch.fire(jobs["back"]) is None
    later(ref, 60)
    old = versions(cluster, name)
    assert len(set(old)) == 1
    done = run(ref.promote(r["submission_id"], approved_by="alice"))
    assert done["promotion"] == "applied", done
    later(ref, 100)
    assert not set(versions(cluster, name)) & set(old)


def test_a_shipped_fix_that_does_not_hold_everywhere_is_undone_on_all_pods():
    ref, cluster, metrics, r = start(stateful_set("db", 5), "statefulset/db")
    was, old = spec_of(cluster, "statefulset/db"), versions(cluster, "statefulset/db")
    assert approve(ref, r)["outcome"] == "confirmed"
    metrics.level = lambda pod, age: 1.6 * 150.0  # what helped one pod did not help all of them together
    done = run(ref.promote(r["submission_id"], approved_by="alice"))
    assert done["promotion"] == "rolled_back", done
    later(ref, 100)
    assert spec_of(cluster, "statefulset/db") == was and versions(cluster, "statefulset/db") == old


def test_where_no_clock_can_be_set_it_says_so_and_nothing_is_left_waiting():
    ref, agent, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    ref.harness.executor._rbac = None
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    assert "leave this computer on until the test is over" in ref.view(r["submission_id"])["sentence"]
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back", done
    assert "db-4 is back as it was. Shipping it changes all 5" in done["verdict"]["sentence"]
    assert len(set(versions(cluster, "statefulset/db"))) == 1
    assert run(ref.promote(r["submission_id"], approved_by="alice"))["promotion"] == "applied"


def test_a_clock_that_was_promised_and_fails_stops_everything_before_it_begins():
    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    was = spec_of(cluster, "statefulset/db")
    cluster.forbidden.add("rbac")
    done = approve(ref, r)
    assert done["outcome"] == "failed_to_apply" and "nothing was written" in done["detail"] and not done["production_touched"], done
    assert spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []


# ── where it would not last ──────────────────────────────────────────────────

def refused(obj, name, *others):
    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=env_level)
    for kind, other in others:
        cluster.add(kind, other)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    assert r["status"] == "blocked" and not cluster.writes, r
    return r["reason"]


def test_a_change_that_would_not_last_is_refused_and_says_where_to_make_it():
    owned = stateful_set("db", 3)
    owned["metadata"]["ownerReferences"] = [{"kind": "Cluster", "name": "db", "uid": "u", "controller": True}]
    assert "belongs to Cluster shop/db, which would put its own version back: make the change in that Cluster" in refused(
        owned, "statefulset/db")
    by_hand = stateful_set("db", 3)
    by_hand["spec"]["updateStrategy"] = {"type": "OnDelete"}
    assert "only replaced when somebody deletes them" in refused(by_hand, "statefulset/db")
    assert "a staged rollout holds back its first 2 pods" in refused(stateful_set("db", 3, partition=2), "statefulset/db")
    ref, agent, cluster, _ = rig(worker("mailer", 3), level=env_level)
    cluster.patch("deployment", "mailer", "shop", {"spec": {"paused": True}})
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    assert r["status"] == "blocked" and "its rollout is paused" in r["reason"], r
    scaler = {"metadata": {"name": "db"}, "spec": {"scaleTargetRef": {"kind": "StatefulSet", "name": "db"}, "minReplicas": 3,
                                                   "maxReplicas": 9}}
    assert "the autoscaler db may change how many pods it runs" in refused(stateful_set("db", 3), "statefulset/db", ("hpa", scaler))
    budget = {"metadata": {"name": "keep-all"}, "spec": {"maxUnavailable": 0, "selector": {"matchLabels": {"app": "db"}}}}
    assert "PodDisruptionBudget keep-all allows no pod to be missing" in refused(
        stateful_set("db", 3), "statefulset/db", ("poddisruptionbudget", budget))


def on_a_timer(target, goes_off=600, **spec):
    """What `sniffdog try` leaves in the cluster: a job that puts the last change back."""
    change = undo.Change(name=kinds.plain(target), kind="template", words=["env POOL changed"], resource=kinds.split(target)[0],
                         before={"object": {}, "template": {}})
    job = undo.timer_job("sniffdog-undo-ch-1", "shop", time.time() + goes_off, "kubectl", "sa", {undo.UNDO_LABEL: "ch_1", **undo.MANAGED},
                         {"sniffdog.io/command": "kubectl set env ...", "sniffdog.io/target": change.ref}, [["version"]])
    job["spec"].update(spec)
    return "cronjob", job


def test_a_workload_whose_last_change_goes_back_by_itself_soon_waits_for_that():
    """The timer of `sniffdog try` only writes where nobody has changed anything since. A fix on top would keep it from going back."""
    said = refused(stateful_set("db", 3), "statefulset/db", on_a_timer("statefulset/db"))
    assert re.search(r"its last change goes back by itself at \d\d:\d\d UTC \(ch_1\)", said) and "`sniffdog try keep ch_1` or `sniffdog try undo ch_1`" in said
    for beside in (on_a_timer("statefulset/other"), on_a_timer("db"), on_a_timer("statefulset/db", suspend=True),  # this one is kept
                   on_a_timer("statefulset/db", goes_off=-7200)):  # and this one failed hours ago, and nobody has cleared it away
        ref, agent, cluster, _ = rig(stateful_set("db", 3), level=env_level)
        cluster.add(*beside)
        assert run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))["verification"] == "part"


def test_an_autoscaler_that_keeps_its_number_is_no_hindrance():
    ref, agent, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    cluster.add("hpa", {"metadata": {"name": "db"}, "spec": {"scaleTargetRef": {"kind": "StatefulSet", "name": "db"}, "minReplicas": 5,
                                                             "maxReplicas": 5}})
    assert run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))["verification"] == "part"


def test_a_single_pod_is_changed_as_a_whole_and_only_with_that_yes():
    ref, cluster, metrics, r = start(stateful_set("db", 1), "statefulset/db")
    assert r["verification"] == "canary" and r["status"] == "awaiting_approval"
    said = ref.view(r["submission_id"])["sentence"]
    assert "Approving applies it to your StatefulSet, because it can only be tried as a whole: it runs a single pod" in said
    with pytest.raises(Refused, match="changes production itself"):
        run(ref.approve(r["submission_id"], by="alice"))
    metrics.warm = 0.01
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["words"] == "improved" and "not proof" in done["verdict"]["sentence"], done


# ── the proof others can check ───────────────────────────────────────────────

def test_a_receipt_carries_the_past_and_can_be_computed_again():
    from backend.harness import receipts

    ref, cluster, _, r = start(stateful_set("db", 5), "statefulset/db")
    ref.harness.causal = CausalConfig()
    approve(ref, r)
    attempt = ref.harness.memory.get_attempt(r["contract_id"])
    sealed = receipts.seal(receipts.build(attempt, None), seq=1, prev_chain=receipts.GENESIS, sign=False)
    measured = sealed["proof"]["measured"]
    assert measured["method"] == "own-past-1" and len(measured["metrics"][0]["before"]["changed"]) == 1
    assert receipts.verify(sealed) == [] and sealed["proof"]["tested_on_copy"] is False
    assert sealed["proof"]["on_part"] == {"changed": 1, "of": 5, "restarted": 2}
    assert "db" in receipts.render_markdown(sealed) and "1 of 5 pods" in receipts.render_markdown(sealed)
    forged = json.loads(json.dumps(sealed))
    forged["proof"]["measured"]["metrics"][0]["before"]["changed"][0] *= 3
    body = {k: v for k, v in forged.items() if k != "integrity"}
    again = receipts.seal(body, seq=1, prev_chain=receipts.GENESIS, sign=False)
    assert any("its measurements give" in p for p in receipts.verify(again))


def our_own_fix(ref, name, **more):
    """Proposed by Sniffdog itself, and not by another agent."""
    from backend.harness import Action, ActionKind, Comparator, Expectation, FixContract
    from backend.harness.contract import ContainerPatch

    c = FixContract(incident_id="i1", entity_id=f"k8s/shop/{name}", failure_type="oom", hypothesis="the cache is too big",
                    source="model", actions=[Action(kind=ActionKind.PATCH_CONTAINER, target=name, namespace="shop",
                                                    container_patch=ContainerPatch(container="app", env={"CACHE": "small"}))],
                    expectations=[Expectation(metric="memory_working_set", comparator=Comparator.DROP_PCT, value=15, within_seconds=300)],
                    **more)
    ref.harness.memory.add_proposed(c)
    return c


def test_our_own_fix_goes_the_same_way_with_one_yes():
    ref, _, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    h, c = ref.harness, our_own_fix(ref, "statefulset/db")
    was = spec_of(cluster, "statefulset/db")
    old = versions(cluster, "statefulset/db")
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome.value == "confirmed" and report.tested_on_copy is False and report.part["state"] == "shipped", report.detail
    assert "on a part of the pods" in report.detail
    later(ref, 60)
    now = spec_of(cluster, "statefulset/db")
    assert not set(versions(cluster, "statefulset/db")) & set(old) and now["updateStrategy"] == was["updateStrategy"]
    assert left_over(cluster) == []


def test_the_readings_of_a_part_come_pod_by_pod():
    """Two groups of different size: what adds up over pods is compared per pod."""
    ref, cluster, metrics, r = start(stateful_set("db", 5), "statefulset/db", level=lambda pod, age: 150.0)
    seen = []
    side = ref.harness._part_side

    async def noted(arms, role, names):
        out = await side(arms, role, names)
        seen.append((role, out["memory_working_set"]))
        return out

    ref.harness._part_side = noted
    approve(ref, r)
    changed, beside = ([v for role, v in seen if role == which] for which in ("treatment", "control"))
    assert changed and abs(sum(changed) / len(changed) - sum(beside) / len(beside)) < 10
    assert isinstance(metrics, Readings)


# ── a workload that Git owns ─────────────────────────────────────────────────

SET_IN_GIT = """\
apiVersion: v1
kind: Service
metadata:
  name: db
---
# the database, three times the memory of last year
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: db
spec:
  serviceName: db
  template:
    spec:
      containers:
        - name: app
          image: shop/db:1
          env:
            - name: CACHE
              value: big
"""


def in_git(ref, cluster, tmp_path):
    import subprocess

    from backend.harness.gitops import ArgoCD, GitOpsConfig, GitOpsHook, WorkloadSource

    from .test_gitops import FakeArgo, RecordingPRs, git

    bare, seed = tmp_path / "deploy.git", tmp_path / "seed"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(bare))
    git(tmp_path, "clone", "--quiet", str(bare), str(seed))
    (seed / "db").mkdir()
    (seed / "db" / "set.yaml").write_text(SET_IN_GIT, encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(seed, "push", "--quiet", "origin", "main")
    cluster.objects[("statefulset", "shop", "db")]["metadata"]["labels"]["app.kubernetes.io/instance"] = "shop-prod"
    api, prs = FakeArgo(), RecordingPRs()
    api.app["metadata"]["name"] = "shop-prod"
    h = ref.harness
    h.hooks.append(GitOpsHook(GitOpsConfig(repo=str(bare), workloads={"shop/db": WorkloadSource(file="{name}/set.yaml")}), h.memory,
                              h.executor, prs=prs, argo=ArgoCD(api, cluster.apps), workdir=tmp_path / "work"))

    def on(branch):
        return subprocess.run(["git", "show", f"{branch}:db/set.yaml"], cwd=bare, capture_output=True, text=True, check=True).stdout

    return api, prs, on


def test_where_git_owns_the_workload_nothing_waits_in_the_cluster(tmp_path):
    ref, agent, cluster, _ = rig(stateful_set("db", 5, env={"CACHE": "big"}), level=env_level)
    api, prs, on = in_git(ref, cluster, tmp_path)
    rules = lambda: [r["name"] for r in api.app["spec"].get("ignoreDifferences") or []]  # noqa: E731
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    assert r["verification"] == "part" and r["part"]["stays"] is False, r
    was, during = spec_of(cluster, "statefulset/db"), []
    interfere(ref, 60, lambda: during.append(rules()))
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back", done
    assert during == [["db"]] and rules() == []  # Argo CD would have put it back in the middle of the test
    assert spec_of(cluster, "statefulset/db") == was and left_over(cluster) == []
    shipped = run(ref.promote(r["submission_id"], approved_by="alice"))
    assert shipped["promotion"] == "pr_opened" and spec_of(cluster, "statefulset/db") == was, shipped
    (pr,) = prs.opened
    assert pr["title"].startswith("fix(db): ") and "proven" in pr["title"]
    text = on(pr["branch"])
    assert "value: small" in text and "# the database, three times the memory of last year" in text


def test_argo_has_no_rule_left_whatever_becomes_of_the_test(tmp_path):
    ref, agent, cluster, _ = rig(stateful_set("db", 5, env={"CACHE": "big"}), level=lambda pod, age: 150.0)
    api, prs, _ = in_git(ref, cluster, tmp_path)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    cluster.reject.add("statefulset")  # the server refuses the first write
    assert approve(ref, r)["outcome"] == "failed_to_apply" and not prs.opened
    assert "ignoreDifferences" not in api.app["spec"]
    cluster.reject.clear()
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    assert approve(ref, r)["outcome"] == "refuted" and "ignoreDifferences" not in api.app["spec"]


# ── the way it is sent ───────────────────────────────────────────────────────

ODD = "a&b <c> \"q\" é ü 😀 \u2028 \\ end"  # what JSON writers disagree on


def over_http(monkeypatch, ref, cluster):
    """The same cluster behind plain requests, as the product talks to a real one."""
    from backend.harness import kube

    from .kube_controllers import Http

    http = Http(cluster)
    monkeypatch.setattr(kube, "get_json", http.get_json)
    monkeypatch.setattr(kube, "request", http.request)
    ref.harness.executor._api = object()
    return http


def test_the_workload_is_read_and_written_in_the_servers_own_words(monkeypatch):
    ref, agent, cluster, _ = rig(stateful_set("db", 5, env={"NOTE": ODD}), level=env_level)
    http = over_http(monkeypatch, ref, cluster)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    was = spec_of(cluster, "statefulset/db")
    done = approve(ref, r)
    assert done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "held", done
    assert sum(method == "PATCH" for method, _ in http.asked) >= 3
    jobs = jobs_of(cluster)
    assert cluster.batch.fire(jobs["back"]) is None and spec_of(cluster, "statefulset/db") == was


@pytest.mark.parametrize("verb,what", [("delete", "pods"), ("create", "pods/eviction")])
def test_who_may_not_restart_pods_is_told_so_before_anything_else(monkeypatch, verb, what):
    from backend.harness import kube

    ref, agent, cluster, _ = rig(stateful_set("db", 5), level=env_level)
    over_http(monkeypatch, ref, cluster)
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group="", namespace="": resource != what)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    assert r["status"] == "blocked" and f"your account may not {verb} {what} in shop" in r["reason"] and not cluster.writes, r


@pytest.mark.parametrize("name,obj", [KINDS[1], KINDS[2]])
def test_only_a_stateful_set_needs_the_right_to_delete_pods(monkeypatch, name, obj):
    """The others are never stuck behind a broken pod, and everywhere else a pod is asked to go."""
    from backend.harness import kube

    ref, agent, cluster, _ = rig(copy.deepcopy(obj), level=env_level, nodes=NODES)
    over_http(monkeypatch, ref, cluster)
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group="", namespace="": resource != "pods")
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": name}), agent))
    assert r["status"] == "awaiting_approval" and r["verification"] == "part", r

    def never(*args, **kw):
        raise AssertionError("a pod was deleted without asking")

    cluster.core.delete_namespaced_pod = never
    assert approve(ref, r)["outcome"] == "confirmed"


def test_a_right_on_a_part_of_a_resource_is_asked_for_as_kubernetes_has_it(monkeypatch):
    from backend.harness import kube

    asked = []
    monkeypatch.setattr(kube, "request", lambda api, method, path, **kw: (asked.append(kw["body"]["spec"]["resourceAttributes"]),
                                                                          (201, b'{"status": {"allowed": true}}'))[1])
    assert kube.can_i(None, "create", "pods/eviction", namespace="shop") and kube.can_i(None, "delete", "pods", namespace="shop")
    assert asked == [{"verb": "create", "resource": "pods", "subresource": "eviction", "group": "", "namespace": "shop"},
                     {"verb": "delete", "resource": "pods", "group": "", "namespace": "shop"}]


# ── a run that was put off ───────────────────────────────────────────────────

@pytest.mark.parametrize("name,obj", [KINDS[0], ("statefulset/db", stateful_set("db", 1))])
def test_a_run_that_was_put_off_says_why_and_breaks_nothing_that_reads_it(name, obj):
    ref, cluster, _, r = start(obj, name)
    was = copy.deepcopy(cluster.objects[("statefulset", "shop", "db")]["spec"])

    async def away(*a, **k):
        raise RuntimeError("connection reset by peer")

    ref.harness.executor.snapshot = away
    done = approve(ref, r)
    assert done["outcome"] == "blocked" and cluster.objects[("statefulset", "shop", "db")]["spec"] == was
    said = done["verdict"]["sentence"]
    assert said.startswith("Blocked for now: ") and "connection reset by peer" in said and "submit it again" in said, said
    assert "only be tried as a whole" not in said  # why it is tried that way is no reason for how it ended
    assert ref.scorecard()["agent:bits"]["blocked"] == 1
