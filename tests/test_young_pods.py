"""A change to a workload that has no unchanged pod to compare with: a restart alone must not look like a fix."""

import copy

import httpx
import pytest

from backend.harness import Action, ActionKind, Comparator, Expectation, FixContract, kinds
from backend.harness.referee import NotPromotable

from .kube_controllers import EPOCH, stateful_set
from .test_kinds import env_level, rig, run, small_cache
from .test_pods_verdict import _prom

DB = "statefulset/db"


def tried(level, warm=300.0, up=6000.0, keeps=None, forget=None, metric="memory_working_set"):
    """One pod that has run for ``up`` seconds and takes minutes to fill its cache."""
    ref, agent, cluster, metrics = rig(stateful_set("db", 1), level=level, warm_up=up)
    metrics.warm, metrics.keeps = warm, keeps
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": DB}), agent))
    if r["status"] == "blocked":
        return ref, cluster, r, None
    metrics.keeps = forget if forget is not None else keeps
    was = copy.deepcopy(cluster.objects[("statefulset", "shop", "db")]["spec"])
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    if done["outcome"] != "confirmed":
        assert cluster.objects[("statefulset", "shop", "db")]["spec"] == was  # whatever it was not, it is undone
    return ref, cluster, r, done


def test_a_restart_that_empties_the_cache_is_not_an_improvement():
    ref, _, _, done = tried(lambda pod, age: 150.0)
    assert done["outcome"] == "refuted" and "it was the restart, not the change" in done["detail"], done
    assert "proven" not in done["verdict"]["words"] or done["verdict"]["words"].startswith("not")


def test_a_change_that_beats_the_last_start_is_an_improvement_and_no_proof():
    ref, _, r, done = tried(env_level)
    assert (done["outcome"], done["evidence"], done["verdict"]["words"]) == ("confirmed", "canary", "improved"), done
    with pytest.raises(NotPromotable, match="StatefulSet shop/db runs this change already, on all of its pods"):
        run(ref.promote(r["submission_id"], approved_by="alice"))


def test_a_second_try_right_after_the_first_waits_until_the_pod_says_something():
    """The pod was put back seconds ago and reads next to nothing: measured by that, no change could look better."""
    ref, agent, cluster, metrics = rig(stateful_set("db", 1), level=env_level, warm_up=6000.0)
    metrics.warm, told, where = 300.0, [], {"namespace": "shop", "deployment": DB}
    r = run(ref.submit(small_cache(workload=where, change=[{"container": "app", "env": {"LOG": "1"}}]), agent))
    assert run(ref.approve(r["submission_id"], by="alice", changes_production=True))["outcome"] == "refuted"
    cluster.clock.t += 15.0
    cluster.catch_up()
    assert 0 < cluster.clock.now() - max(w["ready"] for w in cluster.when.values() if w.get("ready") is not None) < 20  # so young is its pod
    r = run(ref.submit(small_cache(workload=where), agent))
    ref.harness.subscribe(told.append)
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert done["outcome"] == "confirmed" and done["verdict"]["words"] == "improved", done
    kinds = [e["type"] for e in told]
    assert kinds.count("settling") == 1 and kinds.index("settling") < kinds.index("apply"), kinds


def test_a_pod_that_never_got_that_old_is_measured_by_what_it_read_right_before():
    _, _, _, done = tried(lambda pod, age: 150.0, warm=20.0, up=100.0)
    assert done["outcome"] == "refuted", done  # within minutes it reads what it read before
    _, _, _, done = tried(env_level, warm=20.0, up=100.0)
    assert done["outcome"] == "confirmed", done


def test_what_could_not_be_shown_is_said_before_anything_is_changed():
    _, cluster, r, _ = tried(env_level, keeps=3600.0)  # it started longer ago than the metrics are kept
    assert r["status"] == "blocked" and not cluster.writes
    assert "Memory working set is lower after every restart" in r["reason"] and "Claim what it should cure instead" in r["reason"], r["reason"]


def test_a_last_start_that_is_forgotten_in_the_meantime_is_not_an_improvement_either():
    _, _, _, done = tried(env_level, forget=60.0)
    assert done["outcome"] == "inconclusive" and "what it read after the last one is not known" in done["detail"], done


def test_shipping_what_was_compared_with_unchanged_pods_only_has_to_hold():
    ref, agent, cluster, metrics = rig(stateful_set("db", 5), level=env_level)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": DB}), agent))
    assert run(ref.approve(r["submission_id"], by="alice", changes_production=True))["outcome"] == "confirmed"
    asked = []
    metrics.read_pods_ago = lambda *args: asked.append(args)
    assert run(ref.promote(r["submission_id"], approved_by="alice"))["promotion"] == "applied" and not asked


@pytest.mark.parametrize("kind,looks", [(ActionKind.PATCH_CONTAINER, True), (ActionKind.RESTART_DEPLOYMENT, False),
                                        (ActionKind.SCALE_DEPLOYMENT, False)])
def test_only_a_change_that_restarts_pods_by_the_way_has_to_beat_a_restart(kind, looks):
    from backend.harness.contract import ContainerPatch

    ref, _, _, _ = rig(stateful_set("db", 1), level=env_level)
    extra = {"container_patch": ContainerPatch(container="app", env={"A": "1"})} if kind is ActionKind.PATCH_CONTAINER else {}
    params = {"replicas": 2} if kind is ActionKind.SCALE_DEPLOYMENT else {}
    c = FixContract(incident_id="i", entity_id=f"k8s/shop/{DB}", failure_type="oom", hypothesis="the cache is too big",
                    actions=[Action(kind=kind, target=DB, namespace="shop", params=params, **extra)],
                    expectations=[Expectation(metric="memory_working_set", comparator=Comparator.DROP_PCT, value=15, within_seconds=300)])
    starts = run(ref.harness._starts(c))
    assert (list(starts) == ["db-0"] and starts["db-0"] == pytest.approx(EPOCH + 8, abs=2)) if looks else starts is None


def test_prometheus_is_asked_for_the_pods_of_that_time():
    seen = []

    def answer(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": [
            {"metric": {"pod": "db-0"}, "value": [1.0, "150"]}]}})

    source = _prom(answer)
    import time

    now = time.time()
    assert run(source.read_pods_ago(f"k8s/shop/{DB}", "memory_working_set", 86_400)) == {"db-0": 150.0}
    assert abs(float(seen[0]["time"]) - (now - 86_400)) <= 2 and kinds.pod_names(DB) in seen[0]["query"]
