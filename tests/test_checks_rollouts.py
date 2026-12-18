"""Rollout checks: stuck Deployments, StatefulSets and DaemonSets, drains, probes and mass changes."""

import re
from datetime import datetime, timezone

from backend.harness.checks import rollouts as r
from backend.harness.checks.base import SEVERITIES, Snapshot, ts

NOW = ts("2026-12-18T12:00:00Z")


def at(ago):
    return datetime.fromtimestamp(NOW - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(**objects):
    return Snapshot(objects=objects, now=NOW)


def found(fn, s):
    out = list(fn(s))
    for f in out:  # every finding is well formed, whoever the test is about
        assert f.check == fn.__name__ and f.area == "rollouts" and f.severity in SEVERITIES
        assert f.title and len(f.title) <= 230 and f.cause and f.next_step and len(f.evidence) <= 5
        assert "get secret" not in f.command
        # only `ref` keeps the kind in its path: a title says "Deployment shop/web"
        assert not re.search(
            r"\w/(deployment|statefulset|daemonset|poddisruptionbudget|persistentvolumeclaim|cronjob|job|horizontalpodautoscaler|pod|configmap|secret)/",
            f.title,
        ), f.title
    return out


def deploy(name="web", ns="shop", replicas=3, available=3, revision="2", stuck=False, age=7200, paused=False):
    conds = [
        {
            "type": "Available",
            "status": "True" if available else "False",
            "lastTransitionTime": at(3000),
            "reason": "MinimumReplicasAvailable" if available else "MinimumReplicasUnavailable",
        }
    ]
    if stuck:
        conds.append(
            {
                "type": "Progressing",
                "status": "False",
                "reason": "ProgressDeadlineExceeded",
                "message": f'ReplicaSet "{name}-new" has timed out progressing.',
                "lastUpdateTime": at(1200),
                "lastTransitionTime": at(1200),
            }
        )
    else:
        conds.append(
            {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable", "lastTransitionTime": at(age)}
        )
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "creationTimestamp": at(age),
            "generation": 5,
            "annotations": {"deployment.kubernetes.io/revision": revision},
        },
        "spec": {
            "replicas": replicas,
            "paused": paused,
            "selector": {"matchLabels": {"app": name}},
            "template": {"spec": {"containers": [{"name": "app", "image": "shop/web:1.4"}]}},
        },
        "status": {
            "observedGeneration": 5,
            "replicas": replicas,
            "readyReplicas": available,
            "availableReplicas": available,
            "conditions": conds,
        },
    }


def rs(
    name, deployment="web", ns="shop", revision="2", replicas=3, ready=0, age=1800, image="shop/web:1.5", failure=None
):
    conds = (
        [{"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate", "message": failure}] if failure else []
    )
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "creationTimestamp": at(age),
            "annotations": {"deployment.kubernetes.io/revision": revision},
            "ownerReferences": [{"kind": "Deployment", "name": deployment, "uid": "d"}],
        },
        "spec": {"replicas": replicas, "template": {"spec": {"containers": [{"name": "app", "image": image}]}}},
        "status": {"replicas": replicas, "readyReplicas": ready, "availableReplicas": ready, "conditions": conds},
    }


def pod(
    name,
    ns="shop",
    owner=("ReplicaSet", "web-new"),
    age=3600,
    phase="Running",
    ready=True,
    node="n1",
    waiting=None,
    terminated=None,
    last=None,
    restarts=0,
    readiness=False,
    liveness=None,
    startup=False,
    deleting=None,
    finalizers=None,
    unschedulable=None,
    grace=None,
    labels=None,
):
    container = {"name": "app", "image": "shop/web:1.5"}
    if readiness:
        container["readinessProbe"] = {"httpGet": {"path": "/ready", "port": 8080}}
    if liveness:
        container["livenessProbe"] = {"httpGet": {"path": "/live", "port": 8080}, **liveness}
    if startup:
        container["startupProbe"] = {"httpGet": {"path": "/live", "port": 8080}}
    state = (
        {"waiting": waiting}
        if waiting
        else {"terminated": terminated}
        if terminated
        else {"running": {"startedAt": at(age)}}
    )
    conds = [{"type": "Ready", "status": "True" if ready else "False", "lastTransitionTime": at(age - 20)}]
    if unschedulable:
        conds = [
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": unschedulable,
                "lastTransitionTime": at(age - 5),
            }
        ]
    meta = {"name": name, "namespace": ns, "creationTimestamp": at(age), "labels": labels or {"app": "web"}}
    if owner:
        meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "uid": "u", "controller": True}]
    if deleting is not None:
        meta["deletionTimestamp"] = at(deleting)  # seconds since the grace period ran out; negative: still to run
        meta["deletionGracePeriodSeconds"] = grace or 30
    if finalizers:
        meta["finalizers"] = finalizers
    spec = {"nodeName": node, "containers": [container]}
    if grace and deleting is None:
        spec["terminationGracePeriodSeconds"] = grace
    cs = {"name": "app", "ready": ready, "restartCount": restarts, "state": state}
    if last:
        cs["lastState"] = {"terminated": last}
    return {"metadata": meta, "spec": spec, "status": {"phase": phase, "conditions": conds, "containerStatuses": [cs]}}


def event(kind, name, reason, message, ns="shop", ago=60, type_="Warning"):
    return {
        "involvedObject": {"kind": kind, "name": name, "namespace": ns},
        "reason": reason,
        "message": message,
        "type": type_,
        "lastTimestamp": at(ago),
    }


def node(name, ready=True, unschedulable=False):
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": unschedulable},
        "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "Unknown"}]},
    }


PULL = {"reason": "ImagePullBackOff", "message": 'Back-off pulling image "shop/web:1.5"'}


# ── Deployments past their deadline ──────────────────────────────────────────


def test_a_bad_new_version_held_back_while_the_old_one_serves_is_at_risk():
    s = snap(
        deployments=[deploy(available=3, stuck=True)],
        replicasets=[rs("web-new", ready=0), rs("web-old", revision="1", ready=3, age=7000)],
        pods=[pod(f"web-new-{i}", waiting=PULL, ready=False, age=1500, phase="Pending") for i in range(2)]
        + [pod("web-old-1", owner=("ReplicaSet", "web-old"))],
    )
    (f,) = found(r.deployment_rollout_stuck, s)
    assert (f.severity, f.ref) == ("at_risk", "shop/deployment/web")
    assert "old version" in f.title and "pulled" in f.cause and "ImagePullBackOff" in " ".join(f.evidence)
    assert "describe pod web-new-" in f.command and f.since


def test_no_replica_left_is_broken_and_names_the_real_reason():
    s = snap(
        deployments=[deploy(available=0, stuck=True)],
        replicasets=[rs("web-new")],
        pods=[
            pod(
                "web-new-a",
                ready=False,
                restarts=5,
                waiting={"reason": "CrashLoopBackOff", "message": "back-off"},
                last={"reason": "Error", "exitCode": 1},
            )
        ],
    )
    (f,) = found(r.deployment_rollout_stuck, s)
    assert f.severity == "broken" and "crash" in f.cause
    assert "logs" in f.command and "--previous" in f.command


def test_a_rollout_stopped_by_a_quota_has_no_pods_but_says_why():
    msg = 'pods "web-new-x" is forbidden: exceeded quota: compute, requested: cpu=500m, used: cpu=4, limited: cpu=4'
    s = snap(deployments=[deploy(available=2, stuck=True)], replicasets=[rs("web-new", failure=msg)], pods=[])
    (f,) = found(r.deployment_rollout_stuck, s)
    assert "quota" in f.cause and "exceeded quota" in " ".join(f.evidence) and "resourcequota" in f.command


def test_an_unschedulable_new_version():
    s = snap(
        deployments=[deploy(available=3, stuck=True)],
        replicasets=[rs("web-new")],
        pods=[
            pod(
                "web-new-a",
                phase="Pending",
                ready=False,
                age=1500,
                unschedulable="0/3 nodes are available: 3 Insufficient cpu.",
            )
        ],
    )
    (f,) = found(r.deployment_rollout_stuck, s)
    assert "scheduled" in f.cause and "Insufficient cpu" in " ".join(f.evidence)


def test_a_rollout_that_is_still_progressing_or_paused_or_scaled_down_is_silent():
    ok = deploy()
    ok["status"]["conditions"][1] = {"type": "Progressing", "status": "True", "reason": "ReplicaSetUpdated"}
    s = snap(
        deployments=[
            ok,
            deploy("p", paused=True, stuck=True),
            deploy("z", replicas=0, available=0, stuck=True),
            {"metadata": {"name": "bare", "namespace": "shop"}},
        ],
        replicasets=[],
        pods=[],
    )
    assert found(r.deployment_rollout_stuck, s) == []


def test_many_deployments_stuck_the_same_way_are_one_finding():
    ds = [deploy(f"app{i}", available=1, stuck=True) for i in range(6)]
    rss = [rs(f"app{i}-new", deployment=f"app{i}") for i in range(6)]
    pods = [
        pod(f"app{i}-new-a", owner=("ReplicaSet", f"app{i}-new"), waiting=PULL, ready=False, phase="Pending")
        for i in range(6)
    ]
    out = found(r.deployment_rollout_stuck, snap(deployments=ds, replicasets=rss, pods=pods))
    assert len(out) == 1 and out[0].title.startswith("6 Deployments") and len(out[0].evidence) <= 5


# ── nothing available ────────────────────────────────────────────────────────


def test_a_deployment_with_no_ready_replica_that_wants_some():
    s = snap(
        deployments=[deploy(available=0)],
        replicasets=[rs("web-new", revision="2")],
        pods=[
            pod(
                f"web-new-{i}",
                waiting={"reason": "CrashLoopBackOff", "message": "back-off 5m"},
                ready=False,
                restarts=9,
                last={"reason": "OOMKilled", "exitCode": 137},
            )
            for i in range(3)
        ],
    )
    (f,) = found(r.workload_no_available_replicas, s)
    assert (f.severity, f.ref) == ("broken", "shop/deployment/web")
    assert "memory" in f.cause and "0 of 3" in f.title


def test_zero_available_that_is_normal_stays_silent():
    new = deploy("new", available=0, age=120)
    new["status"]["conditions"][0]["lastTransitionTime"] = at(100)
    off = deploy("off", replicas=0, available=0)
    s = snap(
        deployments=[deploy(), new, off, deploy("stuck", available=0, stuck=True)],
        replicasets=[],
        pods=[],
        statefulsets=[{"metadata": {"name": "db", "namespace": "shop"}, "spec": {"replicas": 0}, "status": {}}],
    )
    assert found(r.workload_no_available_replicas, s) == []


def test_a_statefulset_with_nothing_ready():
    sts = {
        "metadata": {"name": "db", "namespace": "shop", "creationTimestamp": at(7200)},
        "spec": {"replicas": 2},
        "status": {"replicas": 2, "readyReplicas": 0},
    }
    s = snap(
        deployments=[],
        statefulsets=[sts],
        replicasets=[],
        pods=[
            pod(
                f"db-{i}",
                owner=("StatefulSet", "db"),
                ready=False,
                restarts=4,
                waiting={"reason": "CrashLoopBackOff", "message": "back-off"},
            )
            for i in range(2)
        ],
    )
    (f,) = found(r.workload_no_available_replicas, s)
    assert f.ref == "shop/statefulset/db" and f.severity == "broken"


# ── StatefulSets ─────────────────────────────────────────────────────────────


def sts(name="db", replicas=3, ready=2, cur="db-1", upd="db-2", policy=None, strategy=None):
    return {
        "metadata": {"name": name, "namespace": "shop", "creationTimestamp": at(86400)},
        "spec": {
            "replicas": replicas,
            **({"podManagementPolicy": policy} if policy else {}),
            **({"updateStrategy": {"type": strategy}} if strategy else {}),
        },
        "status": {"replicas": replicas, "readyReplicas": ready, "currentRevision": cur, "updateRevision": upd},
    }


def test_a_statefulset_update_stuck_on_one_ordinal():
    s = snap(
        statefulsets=[sts()],
        pods=[
            pod(
                "db-2",
                owner=("StatefulSet", "db"),
                ready=False,
                age=1800,
                waiting=PULL,
                labels={"controller-revision-hash": "db-2"},
            ),
            pod("db-1", owner=("StatefulSet", "db"), labels={"controller-revision-hash": "db-1"}),
            pod("db-0", owner=("StatefulSet", "db"), labels={"controller-revision-hash": "db-1"}),
        ],
    )
    (f,) = found(r.statefulset_stuck, s)
    assert (f.severity, f.ref) == ("at_risk", "shop/statefulset/db")
    assert "db-2" in f.title and "db-1" in f.title and "pulled" in f.cause


def test_a_statefulset_whose_first_pod_never_becomes_ready_never_creates_the_rest():
    s = snap(
        statefulsets=[sts(ready=0, cur="db-1", upd="db-1")],
        pods=[
            pod(
                "db-0",
                owner=("StatefulSet", "db"),
                ready=False,
                phase="Pending",
                age=1800,
                unschedulable="0/3 nodes are available: 3 pod has unbound immediate PersistentVolumeClaims.",
            )
        ],
    )
    (f,) = found(r.statefulset_stuck, s)
    assert f.severity == "broken" and "db-0" in f.title and "not created" in f.title


def test_a_healthy_or_parallel_or_ondelete_statefulset_is_silent():
    healthy = sts(ready=3, cur="db-2", upd="db-2")
    pods = [pod(f"db-{i}", owner=("StatefulSet", "db"), labels={"controller-revision-hash": "db-2"}) for i in range(3)]
    bad = [
        pod(
            "db-2",
            owner=("StatefulSet", "db"),
            ready=False,
            age=1800,
            waiting=PULL,
            labels={"controller-revision-hash": "db-2"},
        )
    ]
    assert found(r.statefulset_stuck, snap(statefulsets=[healthy], pods=pods)) == []
    assert found(r.statefulset_stuck, snap(statefulsets=[sts(strategy="OnDelete")], pods=bad + pods[:2])) == []
    fresh = [
        pod(
            "db-2",
            owner=("StatefulSet", "db"),
            ready=False,
            age=90,
            waiting=PULL,
            labels={"controller-revision-hash": "db-2"},
        )
    ]
    assert found(r.statefulset_stuck, snap(statefulsets=[sts()], pods=fresh + pods[:2])) == []


# ── DaemonSets ───────────────────────────────────────────────────────────────


def ds(name="agent", ns="kube-system", desired=3, available=1):
    return {
        "metadata": {"name": name, "namespace": ns, "creationTimestamp": at(86400)},
        "spec": {},
        "status": {
            "desiredNumberScheduled": desired,
            "numberAvailable": available,
            "numberReady": available,
            "numberUnavailable": desired - available,
        },
    }


def dpod(name, node, **kw):
    return pod(name, ns="kube-system", owner=("DaemonSet", "agent"), node=node, **kw)


def test_a_daemonset_that_is_not_running_on_some_nodes():
    s = snap(
        daemonsets=[ds()],
        nodes=[node("n1"), node("n2"), node("n3")],
        pods=[
            dpod("agent-a", "n1"),
            dpod("agent-b", "n2", ready=False, waiting=PULL, age=1500),
            dpod("agent-c", "n3", ready=False, waiting=PULL, age=1500),
        ],
    )
    (f,) = found(r.daemonset_unavailable, s)
    assert (f.severity, f.ref) == ("at_risk", "kube-system/daemonset/agent")
    assert "2 of 3" in f.title and "n2" in f.cause and "pulled" in f.cause


def test_a_daemonset_pod_on_a_dead_node_or_just_rolling_or_optional_is_silent():
    s = snap(
        daemonsets=[ds(), ds("gpu", desired=0, available=0)],
        nodes=[node("n1"), node("n2", ready=False)],
        pods=[
            dpod("agent-a", "n1"),
            dpod("agent-b", "n2", ready=False, age=1500),
            dpod("agent-c", "n1", ready=False, age=60, waiting={"reason": "ContainerCreating"}),
        ],
    )
    assert found(r.daemonset_unavailable, s) == []


# ── PodDisruptionBudgets ─────────────────────────────────────────────────────


def pdb(name="web", expected=3, healthy=3, desired=2, allowed=1, **spec):
    return {
        "metadata": {"name": name, "namespace": "shop"},
        "spec": {"selector": {"matchLabels": {"app": "web"}}, **spec},
        "status": {
            "expectedPods": expected,
            "currentHealthy": healthy,
            "desiredHealthy": desired,
            "disruptionsAllowed": allowed,
        },
    }


def test_a_budget_that_can_never_allow_a_disruption():
    s = snap(poddisruptionbudgets=[pdb(allowed=0, maxUnavailable=0, healthy=3, desired=3)], pods=[])
    (f,) = found(r.pdb_blocks_disruption, s)
    assert (f.severity, f.ref) == ("at_risk", "shop/poddisruptionbudget/web")
    assert "maxUnavailable" in f.cause and "drain" in f.title
    s = snap(poddisruptionbudgets=[pdb(expected=1, healthy=1, desired=1, allowed=0, minAvailable=1)], pods=[])
    assert "minAvailable" in found(r.pdb_blocks_disruption, s)[0].cause


def test_a_budget_blocked_right_now_by_unhealthy_pods_names_them_and_the_cordoned_node():
    pods = [pod("web-a", ready=False, waiting=PULL, node="n1"), pod("web-b", node="n2"), pod("web-c", node="n2")]
    s = snap(
        poddisruptionbudgets=[pdb(allowed=0, healthy=2, desired=2, minAvailable=2)],
        pods=pods,
        nodes=[node("n1"), node("n2", unschedulable=True)],
    )
    (f,) = found(r.pdb_blocks_disruption, s)
    assert "web-a" in " ".join(f.evidence) and "right now" in f.title and "n2" in " ".join(f.evidence)


def test_budgets_that_allow_disruption_or_have_no_status_or_no_pods_are_silent():
    s = snap(
        poddisruptionbudgets=[
            pdb(),
            pdb("fresh", allowed=0),
            pdb("empty", expected=0, healthy=0, desired=0, allowed=0, maxUnavailable=0),
            {"metadata": {"name": "n", "namespace": "shop"}, "spec": {}},
        ],
        pods=[],
    )
    s.objects["poddisruptionbudgets"][1]["status"] = {}
    assert found(r.pdb_blocks_disruption, s) == []


# ── Terminating ──────────────────────────────────────────────────────────────


def test_pods_stuck_terminating_on_a_node_that_is_gone():
    pods = [pod(f"web-{i}", node="n9", deleting=900, ready=False) for i in range(3)]
    (f,) = found(r.pods_stuck_terminating, snap(pods=pods, nodes=[node("n1"), node("n9", ready=False)]))
    assert "n9" in f.title and "3 pods" in f.title and "not Ready" in f.cause and f.severity == "at_risk"


def test_a_pod_held_by_a_finalizer_and_a_statefulset_pod_is_broken():
    p = pod("db-0", owner=("StatefulSet", "db"), deleting=2000, finalizers=["example.com/cleanup"])
    (f,) = found(r.pods_stuck_terminating, snap(pods=[p], nodes=[node("n1")]))
    assert f.severity == "broken" and "example.com/cleanup" in f.cause


def test_a_pod_still_inside_its_grace_period_is_silent():
    inside = pod("web-a", deleting=-20, grace=30, ready=False)
    just = pod("web-b", deleting=60, ready=False)
    assert found(r.pods_stuck_terminating, snap(pods=[inside, just], nodes=[node("n1")])) == []


def test_long_grace_periods_slow_a_drain():
    on_cordoned = [pod(f"web-{i}", node="n2", grace=900) for i in range(2)]
    s = snap(
        pods=on_cordoned + [pod("web-z", node="n1", grace=900)], nodes=[node("n1"), node("n2", unschedulable=True)]
    )
    (f,) = found(r.slow_drain_grace, s)
    assert f.severity == "notice" and "900" in " ".join(f.evidence) and "2 pods" in f.title
    quiet = snap(
        pods=[pod("a", node="n2", grace=30), pod("b", node="n1", grace=900)],
        nodes=[node("n1"), node("n2", unschedulable=True)],
    )
    assert found(r.slow_drain_grace, quiet) == []


# ── probes ───────────────────────────────────────────────────────────────────


def test_a_readiness_probe_failing_on_some_pods():
    pods = [pod("web-new-a", ready=False, readiness=True), pod("web-new-b"), pod("web-new-c")]
    ev = [event("Pod", "web-new-a", "Unhealthy", "Readiness probe failed: HTTP probe failed with statuscode: 503")]
    s = snap(deployments=[deploy()], replicasets=[rs("web-new")], pods=pods, events=ev)
    (f,) = found(r.probe_failures, s)
    assert (f.severity, f.ref) == ("at_risk", "shop/deployment/web")
    assert "1 of 3" in f.title and "statuscode: 503" in " ".join(f.evidence)


def test_a_liveness_probe_that_kills_a_slow_starter():
    last = {"reason": "Error", "exitCode": 137, "startedAt": at(200), "finishedAt": at(170)}
    pods = [
        pod(
            f"web-new-{c}",
            ready=False,
            restarts=6,
            last=last,
            waiting={"reason": "CrashLoopBackOff"},
            liveness={"initialDelaySeconds": 5, "periodSeconds": 5, "failureThreshold": 3},
        )
        for c in "ab"
    ]
    ev = [
        event(
            "Pod", "web-new-a", "Unhealthy", "Liveness probe failed: Get http://10.0.0.3:8080/live: connection refused"
        ),
        event("Pod", "web-new-a", "Killing", "Container app failed liveness probe, will be restarted"),
    ]
    s = snap(
        deployments=[deploy(replicas=3, available=1)],
        replicasets=[rs("web-new")],
        pods=pods + [pod("web-new-c")],
        events=ev,
    )
    (f,) = found(r.probe_failures, s)
    assert "liveness" in f.title.lower() and "start" in f.cause and "startupProbe" in f.next_step


def test_probes_that_pass_or_belong_to_an_already_reported_rollout_are_silent():
    s = snap(
        deployments=[deploy()],
        replicasets=[rs("web-new")],
        pods=[pod("web-new-a", readiness=True), pod("web-new-b")],
        events=[event("Pod", "web-new-a", "Unhealthy", "Readiness probe failed: timeout", ago=3000)],
    )
    assert found(r.probe_failures, s) == []
    stuck = snap(
        deployments=[deploy(available=1, stuck=True)],
        replicasets=[rs("web-new")],
        pods=[pod("web-new-a", ready=False, readiness=True)],
        events=[event("Pod", "web-new-a", "Unhealthy", "Readiness probe failed: timeout")],
    )
    assert found(r.probe_failures, stuck) == [] and len(found(r.deployment_rollout_stuck, stuck)) == 1


# ── a restart wave after a new ReplicaSet ────────────────────────────────────


def test_most_replicas_restarting_right_after_a_new_replicaset_appeared():
    last = {"reason": "Error", "exitCode": 2, "startedAt": at(500), "finishedAt": at(400)}
    pods = [pod(f"web-new-{c}", restarts=4, last=last, age=1500) for c in "abc"]
    s = snap(
        deployments=[deploy()],
        replicasets=[
            rs("web-new", ready=3, age=1700),
            rs("web-old", revision="1", replicas=0, age=7000, image="shop/web:1.4"),
        ],
        pods=pods,
    )
    (f,) = found(r.restart_wave_after_rollout, s)
    assert f.ref == "shop/deployment/web" and "3 of 3" in f.title
    assert "shop/web:1.4" in f.cause and "shop/web:1.5" in f.cause


def test_old_restarts_or_a_few_pods_or_a_quiet_new_replicaset_are_not_a_wave():
    old = {"reason": "Error", "exitCode": 2, "startedAt": at(90000), "finishedAt": at(80000)}
    s = snap(
        deployments=[deploy()],
        replicasets=[rs("web-new", age=1700)],
        pods=[pod("web-new-a", restarts=4, last=old), pod("web-new-b"), pod("web-new-c")],
    )
    assert found(r.restart_wave_after_rollout, s) == []
    quiet = snap(
        deployments=[deploy()], replicasets=[rs("web-new", age=1700)], pods=[pod(f"web-new-{c}") for c in "abc"]
    )
    assert found(r.restart_wave_after_rollout, quiet) == []


# ── deleted or replaced en masse ─────────────────────────────────────────────


def _killed(i, ns, ago=600):
    return event("Pod", f"svc{i}-7d9f8b6c5-bcdfg", "Killing", "Stopping container app", ns=ns, ago=ago)


def test_many_workloads_stopped_and_gone_at_once():
    ev = [_killed(i, f"team{i % 6}") for i in range(30)]
    keep = [deploy("argocd-server", ns="argocd"), deploy("coredns", ns="kube-system")]
    s = snap(events=ev, pods=[], deployments=keep, statefulsets=[], daemonsets=[])
    (f,) = found(r.workloads_deleted_en_masse, s)
    assert f.severity == "at_risk" and "30 workloads" in f.title and "6 namespaces" in f.title
    assert "no object" in f.cause and f.affects == 30


def test_a_rolling_restart_scale_to_zero_or_a_few_deletions_are_silent():
    live = [deploy(f"svc{i}", ns=f"team{i % 6}", replicas=0, available=0) for i in range(30)]
    ev = [_killed(i, f"team{i % 6}") for i in range(30)]
    assert (
        found(r.workloads_deleted_en_masse, snap(events=ev, pods=[], deployments=live, statefulsets=[], daemonsets=[]))
        == []
    )
    few = [_killed(i, "team1") for i in range(4)]
    assert (
        found(r.workloads_deleted_en_masse, snap(events=few, pods=[], deployments=[], statefulsets=[], daemonsets=[]))
        == []
    )
    old = [_killed(i, f"team{i % 6}", ago=7200) for i in range(30)]
    assert (
        found(r.workloads_deleted_en_masse, snap(events=old, pods=[], deployments=[], statefulsets=[], daemonsets=[]))
        == []
    )


def test_pods_replaced_all_at_once_on_an_old_cluster():
    old = [pod(f"keep-{i}", ns="kube-system", age=864000, owner=("ReplicaSet", "k")) for i in range(5)]
    new = [
        pod(f"svc{i}-x-{j}", ns=f"team{i % 4}", owner=("ReplicaSet", f"svc{i}-x"), age=400 + j)
        for i in range(10)
        for j in range(3)
    ]
    ns = [{"metadata": {"name": "kube-system", "creationTimestamp": at(864000 * 3)}}]
    (f,) = found(r.pods_replaced_en_masse, snap(pods=old + new, namespaces=ns))
    assert f.severity == "notice" and "30 pods" in f.title
    new_cluster = [{"metadata": {"name": "kube-system", "creationTimestamp": at(3000)}}]
    assert found(r.pods_replaced_en_masse, snap(pods=old + new, namespaces=new_cluster)) == []
    assert found(r.pods_replaced_en_masse, snap(pods=old + new[:6], namespaces=ns)) == []


def test_a_deployment_with_two_active_replicasets_after_a_finished_rollout():
    s = snap(
        deployments=[deploy()],
        replicasets=[rs("web-new", ready=3, age=7000), rs("web-old", revision="1", replicas=2, ready=2, age=9000)],
    )
    (f,) = found(r.deployment_two_replicasets, s)
    assert f.severity == "notice" and "web-old" in f.title
    fine = snap(
        deployments=[deploy()], replicasets=[rs("web-new", ready=3), rs("web-old", revision="1", replicas=0, age=9000)]
    )
    assert found(r.deployment_two_replicasets, fine) == []


# ── real outages ─────────────────────────────────────────────────────────────


def test_outage_loveholidays():
    """A node-pool upgrade drains one node at a time. Three things make each drain slow, and the API shows them."""
    pods = (
        [pod(f"api-{i}", node="n1", grace=900, owner=("ReplicaSet", "api-x")) for i in range(2)]
        + [pod("api-3", node="n2", owner=("ReplicaSet", "api-x"), ready=False, waiting=PULL, age=1500)]
        + [pod("api-4", node="n2", owner=("ReplicaSet", "api-x"))]
    )
    budgets = [pdb("api", expected=4, healthy=3, desired=3, allowed=0, minAvailable=3)]
    nodes = [node("n1", unschedulable=True), node("n2")]
    s = snap(pods=pods, poddisruptionbudgets=budgets, nodes=nodes)
    assert [f.title for f in found(r.slow_drain_grace, s)] and "15 min" in found(r.slow_drain_grace, s)[0].cause
    (b,) = found(r.pdb_blocks_disruption, s)
    assert b.severity == "at_risk" and "api-3" in " ".join(b.evidence)
    # what the API cannot show: the confused managed instance group and the stuck upgrade operation are cloud-side
    two = snap(
        deployments=[deploy("api")],
        replicasets=[
            rs("api-new", deployment="api", ready=3, age=7000),
            rs("api-old", deployment="api", revision="1", replicas=3, ready=3, age=9000),
        ],
    )
    assert len(found(r.deployment_two_replicasets, two)) == 1


def test_outage_skyscanner():
    """A GitOps tool pruned 478 services in every region. A cluster still has the Killing events for about an hour,
    but nothing says who deleted them; later the only trace is that workloads are missing, which no snapshot shows."""
    ev = [_killed(i, f"team{i % 12}", ago=300 + i) for i in range(60)]
    live = [deploy("argocd-application-controller", ns="argocd"), deploy("coredns", ns="kube-system")]
    (f,) = found(
        r.workloads_deleted_en_masse, snap(events=ev, pods=[], deployments=live, statefulsets=[], daemonsets=[])
    )
    assert f.severity == "at_risk" and "12 namespaces" in f.title and "Git" in f.next_step
    hour_later = [_killed(i, f"team{i % 12}", ago=4000 + i) for i in range(60)]
    assert (
        found(
            r.workloads_deleted_en_masse,
            snap(events=hour_later, pods=[], deployments=live, statefulsets=[], daemonsets=[]),
        )
        == []
    )


def test_outage_prometheuskube_is_invisible_to_the_api():
    """fluent-bit stalled on one node: the DaemonSet pod stayed Running and Ready, its metrics did not move and its
    log was silent. The API has nothing to say, so no check may pretend to; only traffic metrics or a canary log can."""
    s = snap(
        daemonsets=[ds("fluent-bit", ns="logging", desired=3, available=3)],
        nodes=[node("n1"), node("n2"), node("n3")],
        pods=[
            pod(f"fluent-bit-{i}", ns="logging", owner=("DaemonSet", "fluent-bit"), node=f"n{i + 1}") for i in range(3)
        ],
    )
    assert (
        found(r.daemonset_unavailable, s) == []
        and found(r.probe_failures, snap(deployments=[], replicasets=[], pods=s.objects["pods"])) == []
    )


def _mine(module):
    from backend.harness.checks import base

    return [c.fn for c in base._CHECKS.values() if c.fn.__module__ == module.__name__]


def test_a_healthy_cluster_gets_no_finding_at_all():
    """Single-node look-alikes included: a PDB that allows one, a Job pod that finished, a scaled-to-zero workload."""
    sts_ = {
        "metadata": {"name": "db", "namespace": "shop", "creationTimestamp": at(86400)},
        "spec": {"replicas": 2},
        "status": {"replicas": 2, "readyReplicas": 2, "currentRevision": "db-1", "updateRevision": "db-1"},
    }
    pods = [pod(f"web-new-{i}", readiness=True) for i in range(3)]
    pods += [pod(f"db-{i}", owner=("StatefulSet", "db"), labels={"controller-revision-hash": "db-1"}) for i in range(2)]
    pods += [dpod("agent-a", "n1"), pod("job-x", owner=("Job", "report"), phase="Succeeded", ready=False)]
    healthy = snap(
        deployments=[deploy(), deploy("off", replicas=0, available=0)],
        replicasets=[rs("web-new", ready=3), rs("web-old", revision="1", replicas=0, age=9000)],
        statefulsets=[sts_],
        daemonsets=[ds(desired=1, available=1)],
        poddisruptionbudgets=[pdb()],
        pods=pods,
        nodes=[node("n1")],
        namespaces=[{"metadata": {"name": "kube-system", "creationTimestamp": at(900000)}}],
        events=[event("Pod", "web-new-0", "Pulled", "Container image already present", type_="Normal")],
    )
    for fn in _mine(r):
        assert found(fn, healthy) == [], fn.__name__


def test_every_rollout_check_survives_null_and_missing_fields():
    from backend.harness.checks import base

    junk = [
        {},
        {"metadata": None, "spec": None, "status": None},
        {
            "metadata": {"name": None, "ownerReferences": None, "labels": None, "creationTimestamp": None},
            "spec": {"containers": None, "selector": None, "replicas": None},
            "status": {"conditions": None, "containerStatuses": None, "phase": None},
        },
    ]
    everything = Snapshot(objects={k: junk for k in base.RESOURCES}, now=NOW)
    for fn in _mine(r):
        assert isinstance(found(fn, everything), list) and found(fn, Snapshot(now=NOW)) == [], fn.__name__


# ── review fixes ─────────────────────────────────────────────────────────────


def _evicted(name, age=20 * 86400, owner=("ReplicaSet", "web-new")):
    p = pod(name, owner=owner, phase="Failed", ready=False, age=age)
    p["status"]["reason"] = "Evicted"
    p["status"]["message"] = "The node was low on resource: memory."
    p["status"]["containerStatuses"] = []
    return p


def test_a_first_ever_rollout_has_no_old_version_to_serve_or_to_undo():
    pods = [pod("web-new-a"), pod("web-new-b")] + [
        pod(
            "web-new-c",
            phase="Pending",
            ready=False,
            age=1500,
            unschedulable="0/3 nodes are available: 3 Insufficient cpu.",
        )
    ]
    sn = snap(
        deployments=[deploy(replicas=3, available=2, stuck=True, revision="1")],
        replicasets=[rs("web-new", revision="1", replicas=3, ready=2)],
        pods=pods,
    )
    (f,) = found(r.deployment_rollout_stuck, sn)
    assert f.severity == "at_risk" and "2 of 3" in f.title
    assert "old version" not in f.title + f.cause + f.next_step and "rollout undo" not in f.next_step
    older = snap(
        deployments=[deploy(replicas=3, available=2, stuck=True)],
        replicasets=[rs("web-new", ready=0), rs("web-old", revision="1", ready=2, age=7000)],
        pods=pods[2:],
    )
    (g,) = found(r.deployment_rollout_stuck, older)
    assert "old version" in g.title and "rollout undo" in g.next_step


def test_old_evicted_pods_do_not_outvote_the_live_failure():
    cur = pod(
        "web-new-z",
        ready=False,
        restarts=9,
        waiting={"reason": "CrashLoopBackOff", "message": "back-off"},
        last={"reason": "Error", "exitCode": 1},
    )
    sn = snap(
        deployments=[deploy(available=0, stuck=True)],
        replicasets=[rs("web-new")],
        pods=[_evicted(f"web-new-e{i}") for i in range(5)] + [cur],
    )
    (f,) = found(r.deployment_rollout_stuck, sn)
    assert "crash" in f.cause and "evicted" not in f.cause
    zero = snap(
        deployments=[deploy(available=0)],
        replicasets=[rs("web-new")],
        pods=[_evicted(f"web-new-e{i}") for i in range(5)] + [cur],
    )
    (g,) = found(r.workload_no_available_replicas, zero)
    assert "crash" in g.cause


def test_a_budget_counts_only_the_pods_that_are_still_there():
    sick = pod("web-z", ready=False, waiting=PULL)
    sn = snap(
        poddisruptionbudgets=[pdb(expected=1, healthy=0, desired=1, allowed=0, maxUnavailable=1)],
        pods=[_evicted(f"web-e{i}", owner=("ReplicaSet", "web-x")) for i in range(5)] + [sick],
    )
    (f,) = found(r.pdb_blocks_disruption, sn)
    assert "1 of its 1 pods" in f.title and f.covers == {"shop/pod/web-z"}


def test_a_node_with_a_null_spec_does_not_break_the_budget_check():
    sn = snap(
        poddisruptionbudgets=[pdb(allowed=0, maxUnavailable=0)],
        pods=[pod("web-a")],
        nodes=[{"metadata": {"name": "n1"}, "spec": None, "status": None}],
    )
    assert len(found(r.pdb_blocks_disruption, sn)) == 1


def test_a_bare_pod_that_finished_is_not_a_deleted_workload():
    """CI runners are bare pods with random names: their Killing events say nothing about a deployment."""
    ev = [
        event(
            "Pod",
            f"runner-abc{i}-project-{i}-concurrent-0-x{i:04d}",
            "Killing",
            "Stopping container build",
            ns=f"ci-{i % 4}",
            ago=300,
        )
        for i in range(25)
    ]
    sn = snap(events=ev, pods=[], deployments=[deploy("gitlab-runner")], statefulsets=[], daemonsets=[])
    assert found(r.workloads_deleted_en_masse, sn) == []
    cluster_wide = found(
        r.workloads_deleted_en_masse,
        snap(
            events=[_killed(i, f"team{i % 6}") for i in range(40)],
            pods=[],
            deployments=[],
            statefulsets=[],
            daemonsets=[],
        ),
    )
    assert cluster_wide[0].severity == "at_risk" and cluster_wide[0].namespaces == []


def test_pods_stuck_on_a_dead_node_say_to_confirm_the_machine_is_off_first():
    pods = [pod(f"web-{i}", node="n9", deleting=900, ready=False) for i in range(2)]
    (f,) = found(r.pods_stuck_terminating, snap(pods=pods, nodes=[node("n9", ready=False)]))
    assert "powered off" in f.next_step and "out-of-service" in f.next_step
    assert f.covers == {"shop/pod/web-0", "shop/pod/web-1"} and f.namespaces == ["shop"]


def test_with_the_nodes_unreadable_a_stuck_pod_does_not_claim_its_node_is_ready():
    (f,) = found(r.pods_stuck_terminating, snap(pods=[pod("web-0", deleting=900, ready=False)]))
    assert "Ready" not in f.cause.replace("not known", "") and "unknown" in f.cause.lower()


def test_a_statefulset_cause_reads_as_a_sentence():
    sn = snap(
        statefulsets=[sts()],
        pods=[
            pod(
                "db-2",
                owner=("StatefulSet", "db"),
                ready=False,
                age=1800,
                waiting=PULL,
                labels={"controller-revision-hash": "db-2"},
            ),
            pod("db-1", owner=("StatefulSet", "db"), labels={"controller-revision-hash": "db-1"}),
        ],
    )
    (f,) = found(r.statefulset_stuck, sn)
    assert "db-2 its" not in f.cause and "db-2 (" in f.cause


def test_findings_say_everything_they_explain():
    pods = [pod(f"web-new-{c}", waiting=PULL, ready=False, phase="Pending", age=1500) for c in "abc"]
    sn = snap(deployments=[deploy(available=0, stuck=True)], replicasets=[rs("web-new")], pods=pods)
    (f,) = found(r.deployment_rollout_stuck, sn)
    assert f.covers == {f"shop/pod/web-new-{c}" for c in "abc"} and f.namespaces == ["shop"]
    quota = snap(
        deployments=[deploy(available=2, stuck=True)],
        pods=[],
        replicasets=[
            rs(
                "web-new",
                failure='pods "x" is forbidden: exceeded quota: compute, requested: cpu=1, used: cpu=4, limited: cpu=4',
            )
        ],
    )
    (q,) = found(r.deployment_rollout_stuck, quota)
    assert q.covers == {"shop/deployment/web"}
    many = [deploy(f"app{i}", available=1, stuck=True) for i in range(6)]
    rss = [rs(f"app{i}-new", deployment=f"app{i}") for i in range(6)]
    pp = [
        pod(f"app{i}-new-a", owner=("ReplicaSet", f"app{i}-new"), waiting=PULL, ready=False, phase="Pending")
        for i in range(6)
    ]
    (g,) = found(r.deployment_rollout_stuck, snap(deployments=many, replicasets=rss, pods=pp))
    assert g.covers == {f"shop/pod/app{i}-new-a" for i in range(6)}


def test_ranks_put_budgets_and_terminating_pods_after_the_causes():
    from backend.harness.checks import base

    rank = {n: c.rank for n, c in base._CHECKS.items()}
    assert rank["pdb_blocks_disruption"] == rank["pods_stuck_terminating"] == 90
    assert all(rank[n] == 70 for n in ("deployment_rollout_stuck", "workload_no_available_replicas", "probe_failures"))


def test_the_budget_check_is_fast_on_a_big_cluster():
    import time

    pods = [pod(f"d{i}-{j}", ns=f"ns{i % 50}", labels={"app": f"d{i}"}) for i in range(300) for j in range(8)]
    budgets = [
        {
            "metadata": {"name": f"d{i}", "namespace": f"ns{i % 50}"},
            "spec": {"maxUnavailable": 0, "selector": {"matchLabels": {"app": f"d{i}"}}},
            "status": {"expectedPods": 8, "disruptionsAllowed": 0},
        }
        for i in range(300)
    ]
    t = time.perf_counter()
    found(r.pdb_blocks_disruption, snap(pods=pods, poddisruptionbudgets=budgets))
    assert time.perf_counter() - t < 1.0


def test_a_workload_whose_pods_are_all_stuck_terminating_covers_those_pods():
    """So that a dead node's finding, which covers the same pods, can absorb it."""
    db = {
        "metadata": {"name": "db", "namespace": "shop", "creationTimestamp": at(86400)},
        "spec": {"replicas": 1},
        "status": {"replicas": 1, "readyReplicas": 0},
    }
    p = pod("db-0", owner=("StatefulSet", "db"), deleting=1400, ready=False)
    (f,) = found(r.workload_no_available_replicas, snap(deployments=[], replicasets=[], statefulsets=[db], pods=[p]))
    assert f.covers == {"shop/pod/db-0"}


def test_a_first_release_that_runs_out_of_memory_is_not_told_to_roll_back():
    """Seen on a real cluster: every pod OOMKilled in the first version there ever was. There is nothing to go back to."""
    last = {"reason": "OOMKilled", "exitCode": 137, "startedAt": at(500), "finishedAt": at(400)}
    pods = [pod(f"web-new-{c}", restarts=3, last=last, age=1500) for c in "ab"]
    (f,) = found(r.restart_wave_after_rollout, snap(deployments=[deploy()], replicasets=[rs("web-new", age=1700)], pods=pods))
    assert "run out of memory" in f.title and "ReplicaSet" not in f.title
    assert "release" not in f.cause and "roll back" not in f.next_step and "memory" in f.next_step


def test_running_out_of_memory_after_a_new_release_still_names_the_release():
    last = {"reason": "OOMKilled", "exitCode": 137, "startedAt": at(500), "finishedAt": at(400)}
    pods = [pod(f"web-new-{c}", restarts=3, last=last, age=1500) for c in "ab"]
    s = snap(deployments=[deploy()], pods=pods, replicasets=[
        rs("web-new", age=1700), rs("web-old", revision="1", replicas=0, age=7000, image="shop/web:1.4")])
    (f,) = found(r.restart_wave_after_rollout, s)
    assert "run out of memory" in f.title and "release" in f.cause and "roll back" in f.next_step
