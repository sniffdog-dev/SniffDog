"""StatefulSets and DaemonSets are workloads like any other: named, read, changed, watched and put back."""

import asyncio

import pytest
from pydantic import ValidationError

from backend.harness import FixHarness, FixMemory
from backend.harness import kinds
from backend.harness.causal import CausalConfig
from backend.harness.collab import Workspace
from backend.harness.executors import K8sDeploymentExecutor
from backend.harness.prometheus import (PrometheusMetricSource, k8s_entity_id, load_queries, parse_k8s_entity, per_pod,
                                        pods_entity)
from backend.harness.referee import Referee, Refused, Submission

from .harness_helpers import FakeClock
from .kube_controllers import EPOCH, MovingCluster, Readings, daemon_set, ready, stateful_set, worker


def run(coro):
    return asyncio.run(coro)


def executor(cluster) -> K8sDeploymentExecutor:
    return K8sDeploymentExecutor(cluster.apps, cluster.core, cluster.networking, cluster.discovery, cluster.batch,
                                 rbac_v1=cluster.rbac, policy_v1=cluster.policy, autoscaling_v2=cluster.autoscaling)


def as_a_whole(ref) -> None:
    """No part first: what is left is a check before and after, as for a workload of a single pod."""
    from backend.harness.parts import NoPart

    async def none(*args):
        raise NoPart("this test looks at the other way")

    ref.harness.executor.plan_part = none


def rig(*objects, level=None, nodes=("node-0", "node-1", "node-2"), warm_up=120.0):
    """A cluster where these workloads have been running for a while, and a referee on it."""
    clock = FakeClock()
    cluster = MovingCluster(clock, nodes=nodes)
    for obj in objects:
        kind = "statefulset" if "serviceName" in obj["spec"] else "deployment" if "replicas" in obj["spec"] else "daemonset"
        cluster.add(kind, obj)
    clock.t += warm_up
    cluster.catch_up()
    cluster.writes.clear()
    memory, metrics = FixMemory(), Readings(cluster, level)
    harness = FixHarness(memory, [], metrics, executor(cluster), poll_interval=5.0, clock=clock.now, sleep=clock.sleep,
                         wall=lambda: EPOCH + clock.now(), causal=CausalConfig(batch_seconds=20, warmup_seconds=30))
    workspace = Workspace(memory)
    agent, _ = workspace.create_agent("bits")
    return Referee(harness, workspace=workspace), agent, cluster, metrics


def env_level(pod, age):
    """150 MiB, and half of it once the cache is small."""
    env = {e["name"]: e["value"] for e in pod["spec"]["containers"][0]["env"]}
    return 75.0 if env.get("CACHE") == "small" else 150.0


def small_cache(**kw):
    return Submission(**{"change": [{"container": "app", "env": {"CACHE": "small"}}],
                         "claim": {"metric": "memory_working_set", "direction": "down", "min_effect_pct": 15}, **kw})


# ── names ────────────────────────────────────────────────────────────────────

def test_a_deployment_keeps_its_plain_name_and_the_others_carry_their_kind():
    assert kinds.split("checkout") == ("deployment", "checkout") and kinds.target("deployment", "checkout") == "checkout"
    assert kinds.split("statefulset/db") == ("statefulset", "db") and kinds.target("daemonset", "agent") == "daemonset/agent"
    assert [kinds.kind_of(w) for w in ("StatefulSet", "sts", "daemonsets.apps", "deploy", "Job", None)] == [
        "statefulset", "statefulset", "daemonset", "deployment", None, None]
    assert kinds.where("shop", "checkout") == "shop/checkout" and kinds.where("shop", "statefulset/db") == "StatefulSet shop/db"
    assert kinds.is_target("statefulset/db") and not kinds.is_target("job/db") and not kinds.is_target("statefulset/")
    with pytest.raises(ValueError, match="not a workload"):
        kinds.split("job/report")


def test_every_way_to_name_a_workload_in_a_submission():
    def named(**workload):
        return Submission(workload={"namespace": "shop", **workload}, rollback=True).workload.deployment

    assert named(deployment="checkout") == "checkout"  # as it has always been written
    assert named(kind="StatefulSet", name="db") == named(statefulset="db") == named(deployment="statefulset/db") == "statefulset/db"
    assert named(kind="ds", name="agent") == "daemonset/agent" and named(kind="Deployment", name="checkout") == "checkout"
    assert named(name="db") == "db"  # whatever is called that: looked up when it is submitted
    # what is kept reads back the same, and an older version finds a Deployment's name where it expects one
    kept = Submission(workload={"namespace": "shop", "kind": "StatefulSet", "name": "db"}, rollback=True).model_dump_json()
    assert '"deployment":"statefulset/db"' in kept and Submission.model_validate_json(kept).workload.deployment == "statefulset/db"


def test_what_cannot_be_tested_says_what_to_do_instead():
    for kind, said in (("CronJob", "kubectl create job --from=cronjob/report report-test"), ("Job", "Create it again"),
                       ("Pod", "name the Deployment, StatefulSet or DaemonSet it belongs to"), ("Service", "not to a Service")):
        with pytest.raises(ValidationError) as wrong:
            Submission(workload={"namespace": "shop", "kind": kind, "name": "report"}, rollback=True)
        assert said in str(wrong.value)
    with pytest.raises(ValidationError, match="not two names"):
        Submission(workload={"namespace": "shop", "deployment": "a", "kind": "StatefulSet", "name": "b"}, rollback=True)
    with pytest.raises(ValidationError, match="not a workload"):
        Submission(workload={"namespace": "shop", "deployment": "job/report"}, rollback=True)


def test_a_bare_name_finds_the_one_workload_that_has_it():
    ref, agent, cluster, _ = rig(stateful_set("db"), daemon_set("agent"), worker("mailer"), stateful_set("both"),
                                 daemon_set("both"))
    find = ref.harness.executor.find_kind
    assert run(find("shop", "db")) == "statefulset/db" and run(find("shop", "agent")) == "daemonset/agent"
    assert run(find("shop", "mailer")) is None  # there is a Deployment: it is meant, as always
    assert run(find("shop", "nobody")) is None and run(find("shop", "both")) is None
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "db"}), agent))
    assert ref.store.get(r["submission_id"])["deployment"] == "statefulset/db"


# ── what Prometheus is asked ─────────────────────────────────────────────────

def made(name, cut=58):
    """The name Kubernetes gives a pod: of a longer one it keeps so many characters before the five it makes up."""
    return f"{name}-"[:cut] + "x2k4q"


def test_the_pods_of_a_workload_are_known_by_their_names_and_no_others():
    import re

    def fits(target, pod):
        return re.fullmatch(kinds.pod_names(target), pod) is not None

    # hashes as real clusters have made them
    for tag in ("66b6c48dd5", "558bd4d5db", "74ff55c5b", "6d94bc8694", "7854ff8877", "6799fc88d8", "7b544877d5", "957fdf8bc", "5dd5756b68"):
        assert fits("app", f"app-{tag}-lj4xq"), tag
    assert fits("statefulset/app", "app-0") and fits("statefulset/app", "app-1204") and fits("daemonset/app", "app-x7k2p")
    others = {
        "app-abc-66b6c48dd5-lj4xq": "a Deployment app-abc", "app-abc-0": "a StatefulSet app-abc", "app-bcd-x7k2p": "a DaemonSet app-bcd",
        "app-28391234-x7k2p": "a run of the CronJob app", "app-sdt1a2b3c-66b6c48dd5-lj4xq": "a copy of app", "app": "a pod by itself",
        "my-app-66b6c48dd5-lj4xq": "a Deployment my-app", "app2-0": "a StatefulSet app2", "app-abc-1-0": "a StatefulSet app-abc-1"}
    for pod, whose in others.items():
        assert not any(fits(t, pod) for t in ("app", "statefulset/app", "daemonset/app")), f"{pod} is of {whose}"
    assert not fits("app", "app-0") and not fits("app", "app-x7k2p") and not fits("statefulset/app", "app-x7k2p")
    assert not fits("daemonset/app", "app-0") and not fits("app.v1", "appXv1-66b6c48dd5-lj4xq") and fits("app.v1", "app.v1-66b6c48dd5-lj4xq")


@pytest.mark.parametrize("length", [8, 45, 46, 47, 48, 50, 56, 57, 58, 60, 63])
def test_of_a_long_name_kubernetes_keeps_the_beginning(length):
    import re

    name = ("payments-reconciliation-worker-eu-central-production-canary-blue" * 2)[:length].rstrip("-")
    for tag in ("66b6c48dd5", "74ff55c5b", "957fdf8b"):
        pod = made(f"{name}-{tag}")
        assert len(pod) <= 63 and re.fullmatch(kinds.pod_names(name), pod), (pod, kinds.pod_names(name))
        assert re.fullmatch(kinds.pod_names(name, tag), pod)
    assert re.fullmatch(kinds.pod_names(f"daemonset/{name}"), made(name))
    assert re.fullmatch(kinds.pod_names(f"statefulset/{name}"), f"{name}-12")


def test_a_query_somebody_wrote_with_the_pattern_of_the_docs_finds_the_same_pods():
    mine = 'sum(jobs_done{namespace="$namespace",pod=~"$deployment-[a-z0-9]+-[a-z0-9]+"})'
    source = PrometheusMetricSource("http://prom", queries={**load_queries(), "jobs": mine})
    assert source.query_for(k8s_entity_id("shop", "statefulset/db"), "jobs") == (
        f'sum(jobs_done{{namespace="shop",pod=~"{kinds.pod_names("statefulset/db")}"}})')
    assert source.query_for(pods_entity("shop", ["db-4", "db-3"]), "jobs") == 'sum(jobs_done{namespace="shop",pod=~"db-4|db-3"})'


def test_each_kind_is_measured_on_its_own_pods():
    source = PrometheusMetricSource("http://prom", queries=load_queries())
    ask = lambda target, metric="memory_working_set": source.query_for(k8s_entity_id("shop", target), metric)  # noqa: E731
    for name in ("checkout", "statefulset/db", "daemonset/agent"):
        assert f'pod=~"{kinds.pod_names(name)}"' in ask(name) and "$" not in ask(name)
    assert ask("statefulset/db", "available_replicas") == (
        'kube_statefulset_status_replicas_available{namespace="shop",statefulset="db"}')
    assert "kube_daemonset_status_number_available" in ask("daemonset/agent", "available_replicas")
    assert "kube_deployment_status_replicas_available" in ask("checkout", "available_replicas")
    some = pods_entity("shop", ["db-4", "db-3"])
    assert 'pod=~"db-4|db-3"' in source.query_for(some, "memory_usage")
    assert source.query_for(some, "available_replicas") is None  # a count of the whole workload says nothing about two pods
    assert parse_k8s_entity("k8s/shop/statefulset/db") == ("shop", "statefulset/db") and parse_k8s_entity(some) is None
    assert "sum by (pod)" in source._fill("k8s/shop/statefulset/db", per_pod(load_queries()["cpu_usage"]))


# ── health, changing and putting back ────────────────────────────────────────

def test_health_reads_the_same_for_every_kind():
    ref, _, cluster, _ = rig(stateful_set("db", 3), daemon_set("agent"), stateful_set("half", 4, partition=2))
    health = ref.harness.executor.health
    for target, pods in (("statefulset/db", 3), ("daemonset/agent", 3), ("statefulset/half", 4)):
        seen = run(health("shop", target))
        assert seen.problems == [] and (seen.desired, seen.available) == (pods, pods), (target, seen.problems)
    cluster.why_not = lambda pod: "CrashLoopBackOff" if pod["spec"]["nodeName"] == "node-1" and "agent" in pod["metadata"][
        "name"] else None
    ref.harness._clock.__self__.t += 60
    seen = run(health("shop", "daemonset/agent"))
    assert "CrashLoopBackOff" in seen.broken and any("2 of 3 pods are ready" in p for p in seen.problems)


@pytest.mark.parametrize("target,obj", [("statefulset/db", stateful_set("db", 3)), ("daemonset/agent", daemon_set("agent"))])
def test_a_change_is_applied_checked_and_undone_like_a_deployments(target, obj):
    import copy

    was = copy.deepcopy(obj["spec"]["template"])
    for level, outcome in ((env_level, "confirmed"), (lambda pod, age: 150.0, "refuted")):
        ref, agent, cluster, metrics = rig(copy.deepcopy(obj), level=level)
        metrics.warm = 0.01  # pods that are what they are from the start: age is another test's matter
        as_a_whole(ref)
        r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": target}), agent))
        assert r["status"] == "awaiting_approval" and r["verification"] == "canary", r
        done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
        assert done["outcome"] == outcome, done
        kind, name = kinds.split(target)
        now = cluster.get(kind, name)["spec"]["template"]
        assert (now == was) is (outcome == "refuted")
        ref.harness._clock.__self__.t += 60
        assert all(ready(p) for p in cluster.pods_of(target).values())


# ── the pod a StatefulSet waits for ──────────────────────────────────────────

def broken_by(value):
    return lambda spec: "CrashLoopBackOff" if {"name": "MODE", "value": value} in spec["containers"][0]["env"] else None


def test_a_statefulset_that_waits_for_a_broken_pod_gets_the_fix_and_only_then():
    """Kubernetes alone never gets there: it waits for the broken pod to be ready before it replaces it."""
    ref, _, cluster, _ = rig(stateful_set("db", 3, env={"MODE": "ok"}))
    clock, ex = ref.harness._clock.__self__, ref.harness.executor
    cluster.why_broken = broken_by("bad")

    def set_mode(value):
        patched = cluster.get("statefulset", "db")["spec"]["template"]["spec"]["containers"]
        patched[0]["env"] = [{"name": "MODE", "value": value}]
        cluster.patch("statefulset", "db", "shop", {"spec": {"template": {"spec": {"containers": patched}}}})

    set_mode("bad")
    clock.t += 120
    assert [n for n, p in cluster.pods_of("statefulset/db").items() if not ready(p)] == ["db-2"]
    set_mode("ok")  # the template is right again
    clock.t += 600
    assert [n for n, p in cluster.pods_of("statefulset/db").items() if not ready(p)] == ["db-2"]  # and it helps nothing
    assert run(ex.unstick("shop", "statefulset/db")) == ["db-2"]
    clock.t += 60
    assert all(ready(p) for p in cluster.pods_of("statefulset/db").values())
    assert run(ex.rollout("shop", "statefulset/db")) == {"of": 3, "updated": 3, "available": 3}
    assert run(ex.unstick("shop", "statefulset/db")) == []  # nothing is in the way: nothing is deleted


def test_a_failed_fix_of_a_statefulset_is_really_undone():
    ref, agent, cluster, _ = rig(stateful_set("db", 3, env={"MODE": "ok"}))
    as_a_whole(ref)
    cluster.why_broken = broken_by("bad")
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "kind": "StatefulSet", "name": "db"},
                                   change=[{"container": "app", "env": {"MODE": "bad"}}]), agent))
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert done["outcome"] == "aborted" and "CrashLoopBackOff" in done["detail"], done
    pods = cluster.pods_of("statefulset/db")
    assert ("pod", "db-2", "delete") in cluster.writes  # it was in the way of its own undo
    ref.harness._clock.__self__.t += 30
    assert all(ready(p) for p in cluster.pods_of("statefulset/db").values()) and len(pods) == 3


def test_a_healthy_or_starting_pod_is_never_deleted_to_make_way():
    sts = stateful_set("db", 3, partition=1)
    sts["metadata"]["generation"] = 4
    sts["status"] = {"observedGeneration": 4, "updateRevision": "db-new", "currentRevision": "db-old"}

    def pod(number, revision, up, **meta):
        return {"metadata": {"name": f"db-{number}", "labels": {"controller-revision-hash": revision}, **meta},
                "status": {"conditions": [{"type": "Ready", "status": "True" if up else "False"}]}}

    pods = [pod(0, "db-old", True), pod(1, "db-old", False), pod(2, "db-new", True)]
    assert kinds.in_the_way(sts, pods) == ["db-1"]
    # never two at once: while another one is still coming up or on its way out, the set is given its time
    assert kinds.in_the_way(sts, [*pods[:2], pod(2, "db-new", False)]) == []
    assert kinds.in_the_way(sts, [*pods[:2], pod(2, "db-new", True, deletionTimestamp="now")]) == []
    assert kinds.in_the_way(sts, [pod(0, "db-old", False), *pods[1:]]) == []  # 0 keeps its version: the set waits for it first
    assert kinds.in_the_way(sts, [pod(1, "db-old", True)]) == []
    assert kinds.in_the_way(sts, [pod(1, "db-old", False, deletionTimestamp="now")]) == []
    # a set that replaces its pods in any order doesn't wait for a broken one
    assert kinds.in_the_way({**sts, "spec": {**sts["spec"], "podManagementPolicy": "Parallel"}}, pods) == []
    assert kinds.in_the_way({**sts, "spec": {**sts["spec"], "updateStrategy": {"type": "Recreate"}}}, pods) == []
    assert kinds.in_the_way({**sts, "status": {**sts["status"], "observedGeneration": 3}}, pods) == []  # not looked at yet
    assert kinds.in_the_way({**sts, "spec": {**sts["spec"], "updateStrategy": {"type": "OnDelete"}}}, pods) == []
    # the partition counts pods, wherever their numbers start
    later = {**sts, "spec": {**sts["spec"], "ordinals": {"start": 5}}}
    assert kinds.in_the_way(later, [pod(5, "db-old", True), pod(6, "db-old", False)]) == ["db-6"]


def test_a_pod_that_lost_its_readiness_for_a_moment_is_not_broken():
    sts = stateful_set("db", 3)
    sts["metadata"]["generation"] = 4
    sts["status"] = {"observedGeneration": 4, "updateRevision": "db-new", "currentRevision": "db-old"}

    def pod(number, since, reason=""):
        return {"metadata": {"name": f"db-{number}", "labels": {"controller-revision-hash": "db-old"}}, "status": {
            "conditions": [{"type": "Ready", "status": "False", "lastTransitionTime": since}],
            "containerStatuses": [{"name": "app", "state": {"waiting": {"reason": reason}} if reason else {"running": {}}}]}}

    now = kinds.unready_since(pod(1, "2026-12-24T00:01:00Z"))
    assert kinds.in_the_way(sts, [pod(1, "2026-12-24T00:00:50Z")], now=now) == []  # ten seconds: a probe that failed, a new leader
    assert kinds.in_the_way(sts, [pod(1, "2026-12-24T00:00:00Z")], now=now) == ["db-1"]
    assert kinds.in_the_way(sts, [pod(1, "2026-12-24T00:00:50Z", "CrashLoopBackOff")], now=now) == ["db-1"]
    assert kinds.in_the_way(sts, [pod(1, "2026-12-24T00:00:50Z")], 0.0, now) == ["db-1"]  # it runs what was taken back
    both = [pod(2, "2026-12-24T00:00:00Z"), pod(1, "2026-12-24T00:00:00Z")]
    assert kinds.in_the_way(sts, both, now=now) == ["db-1", "db-2"]  # all of it is down: in the order the set goes by


# ── going back to an earlier revision ────────────────────────────────────────

@pytest.mark.parametrize("target,obj", [("statefulset/db", stateful_set("db", 3)), ("daemonset/agent", daemon_set("agent"))])
def test_a_rollback_reads_the_revisions_kubernetes_keeps(target, obj):
    import copy

    ref, agent, cluster, _ = rig(copy.deepcopy(obj))
    kind, name = kinds.split(target)
    containers = cluster.get(kind, name)["spec"]["template"]["spec"]["containers"]
    was = containers[0]["image"]
    cluster.patch(kind, name, "shop", {"spec": {"template": {"spec": {"containers": [{**containers[0], "image": "shop/x:3"}]}}}})
    ref.harness._clock.__self__.t += 120
    sub = small_cache(workload={"namespace": "shop", "deployment": target}, change=[], rollback=True)
    action = run(ref.harness.executor.prepare_action(sub.actions("agent:bits")[0]))
    assert action.params == {"revision": 1, "from_revision": 2} and "shop/x:3" in action.description
    ex = ref.harness.executor
    snap = run(ex.snapshot(action))
    assert run(ex.dry_run(action, snap)).ok and run(ex.apply(action, snap)).ok
    assert cluster.get(kind, name)["spec"]["template"]["spec"]["containers"][0]["image"] == was
    assert run(ex.rollback(action, snap)).ok
    assert cluster.get(kind, name)["spec"]["template"]["spec"]["containers"][0]["image"] == "shop/x:3"
    with pytest.raises(Exception, match="no earlier revision 9"):
        run(ex.prepare_action(action.model_copy(update={"params": {"revision": 9}})))


def test_what_only_a_deployment_can_do_is_refused_in_words():
    ref, agent, _, _ = rig(stateful_set("db", 3), daemon_set("agent"))
    where = {"namespace": "shop", "deployment": "statefulset/db"}
    with pytest.raises(Refused, match="how a StatefulSet replaces its pods can't be changed through Sniffdog"):
        run(ref.submit(Submission(workload=where, strategy={"type": "RollingUpdate", "max_surge": 1}), agent))
    from backend.harness import Action, ActionKind

    scale = Action(kind=ActionKind.SCALE_DEPLOYMENT, target="daemonset/agent", namespace="shop", params={"delta": 1})
    ex = ref.harness.executor
    assert "one pod on each of its nodes" in run(ex.dry_run(scale, run(ex.snapshot(scale)))).detail
    scale.target = "statefulset/db"
    snap = run(ex.snapshot(scale))
    assert run(ex.dry_run(scale, snap)).ok and run(ex.apply(scale, snap)).ok and run(ex.rollback(scale, snap)).ok


def test_pods_that_are_away_for_a_moment_are_no_improvement():
    """Together the pods use less memory while one of them restarts. Only what they read once all of them run the change
    says anything, however soon the claim seems to hold."""
    ref, agent, cluster, metrics = rig(stateful_set("db", 3), level=lambda pod, age: 150.0)
    metrics.warm = 0.01
    as_a_whole(ref)
    seen = []
    ref.harness.subscribe(lambda e: seen.append((ref.harness._clock(), e["type"])))
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert done["outcome"] == "refuted", done
    applied, judged = (next(t for t, kind in seen if kind == k) for k in ("apply", "verdict"))
    assert judged - applied >= 300 + 3 * cluster.starts_in  # the five minutes of the claim began after the rollout


@pytest.mark.parametrize("probe,ended", [({"failureThreshold": 60, "periodSeconds": 10}, "confirmed"), (None, "inconclusive")])
def test_a_database_that_may_take_ten_minutes_to_start_is_given_them(probe, ended):
    obj = stateful_set("db", 3)
    if probe:
        obj["spec"]["template"]["spec"]["containers"][0]["startupProbe"] = probe
    ref, agent, cluster, _ = rig(obj, level=env_level, warm_up=9000.0)
    cluster.starts_in = 400.0
    as_a_whole(ref)
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"}), agent))
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert done["outcome"] == ended, done
    assert probe or "nothing has moved for 6 minutes" in done["detail"]


def test_how_long_a_pod_may_take_is_what_its_owner_says():
    def takes(pod, **container):
        return kinds.starts_within({"spec": {"template": {"spec": {"containers": [{"name": "app"}, {"name": "x", **container}], **pod}}}})

    assert takes({}) == 30 and takes({"terminationGracePeriodSeconds": 120}) == 120
    assert takes({}, startupProbe={"httpGet": {}}) == 60 and takes({}, readinessProbe={"initialDelaySeconds": 90}) == 120
    assert takes({}, startupProbe={"initialDelaySeconds": 30, "failureThreshold": 30, "periodSeconds": 20}) == 660
    assert takes({"terminationGracePeriodSeconds": 7200}) == 1800  # nobody waits half a day


def test_a_rollout_that_gets_stuck_is_not_waited_for_forever():
    ref, agent, cluster, _ = rig(stateful_set("db", 3, env={"MODE": "ok"}), level=lambda pod, age: 150.0)
    as_a_whole(ref)
    cluster.why_broken = lambda spec: "Pending" if {"name": "MODE", "value": "bad"} in spec["containers"][0]["env"] else None
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "statefulset/db"},
                                   change=[{"container": "app", "env": {"MODE": "bad"}}]), agent))
    done = run(ref.approve(r["submission_id"], by="alice", changes_production=True))
    assert done["outcome"] == "inconclusive" and "the rollout got stuck: 1 of 3 pods run the change" in done["detail"], done
    ref.harness._clock.__self__.t += 30
    assert all(ready(p) for p in cluster.pods_of("statefulset/db").values())  # and it is back
