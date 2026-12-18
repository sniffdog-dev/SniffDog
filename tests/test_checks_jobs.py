"""Job, CronJob and HorizontalPodAutoscaler checks."""

import re
from datetime import datetime, timezone

from backend.harness.checks import jobs as j
from backend.harness.checks.base import SEVERITIES, Snapshot, ts

NOW = ts("2026-12-18T12:00:00Z")  # a Friday


def at(ago):
    return datetime.fromtimestamp(NOW - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(**objects):
    return Snapshot(objects=objects, now=NOW)


def found(fn, sn):
    out = list(fn(sn))
    for f in out:  # every finding is well formed, whoever the test is about
        assert f.check == fn.__name__ and f.area == "jobs" and f.severity in SEVERITIES
        assert f.title and len(f.title) <= 230 and f.cause and f.next_step and len(f.evidence) <= 5
        assert "get secret" not in f.command
        # only `ref` keeps the kind in its path: a title says "Deployment shop/web"
        assert not re.search(
            r"\w/(deployment|statefulset|daemonset|poddisruptionbudget|persistentvolumeclaim|cronjob|job|horizontalpodautoscaler|pod|configmap|secret)/",
            f.title,
        ), f.title
    return out


MESSAGES = {
    "BackoffLimitExceeded": "Job has reached the specified backoff limit",
    "DeadlineExceeded": "Job was active longer than specified deadline",
}


def job(
    name="report",
    ns="batch",
    failed=0,
    active=0,
    succeeded=0,
    reason=None,
    complete=False,
    age=7200,
    finished=1800,
    cron=None,
    backoff=None,
    memory_limit=True,
    suspend=False,
    start=None,
):
    conds = []
    if reason:
        conds.append(
            {
                "type": "Failed",
                "status": "True",
                "reason": reason,
                "message": MESSAGES.get(reason, reason),
                "lastTransitionTime": at(finished),
            }
        )
    if complete:
        conds.append({"type": "Complete", "status": "True", "lastTransitionTime": at(finished)})
    meta = {"name": name, "namespace": ns, "creationTimestamp": at(age)}
    if cron:
        meta["ownerReferences"] = [{"kind": "CronJob", "name": cron, "controller": True}]
    container = {"name": "main", "image": "batch/report:2"}
    if memory_limit:
        container["resources"] = {"limits": {"memory": "1Gi"}}
    sp = {"template": {"spec": {"containers": [container]}}, "suspend": suspend}
    if backoff is not None:
        sp["backoffLimit"] = backoff
    return {
        "metadata": meta,
        "spec": sp,
        "status": {
            "failed": failed,
            "active": active,
            "succeeded": succeeded,
            "conditions": conds,
            **({"startTime": at(start if start is not None else age)}),
        },
    }


def jpod(
    name,
    owner,
    ns="batch",
    phase="Failed",
    reason=None,
    message=None,
    node="n1",
    exit_code=1,
    term_reason="Error",
    waiting=None,
    age=3000,
):
    cs = {
        "name": "main",
        "ready": False,
        "restartCount": 0,
        "state": {"waiting": waiting}
        if waiting
        else {"terminated": {"reason": term_reason, "exitCode": exit_code, "message": "boom: connection refused"}},
    }
    st = {"phase": phase, "containerStatuses": [cs]}
    if reason:
        st["reason"], st["message"] = reason, message or ""
    return {
        "metadata": {
            "name": name,
            "namespace": ns,
            "creationTimestamp": at(age),
            "ownerReferences": [{"kind": "Job", "name": owner, "controller": True}],
        },
        "spec": {"nodeName": node, "containers": [{"name": "main"}]},
        "status": st,
    }


def node(name, ready=True, pressure=None):
    conds = [{"type": "Ready", "status": "True" if ready else "Unknown"}]
    if pressure:
        conds.append({"type": pressure, "status": "True"})
    return {"metadata": {"name": name}, "spec": {}, "status": {"conditions": conds}}


# ── Jobs that failed ─────────────────────────────────────────────────────────


def test_a_job_that_hit_its_backoff_limit_says_why_its_pods_failed():
    sn = snap(
        jobs=[job(failed=7, reason="BackoffLimitExceeded")],
        pods=[jpod(f"report-{i}", "report") for i in range(3)],
        cronjobs=[],
    )
    (f,) = found(j.job_failed, sn)
    assert (f.severity, f.ref) == ("at_risk", "batch/job/report")
    assert "backoff" in f.title.lower() and "exit code 1" in " ".join(f.evidence) and "logs" in f.command


def test_a_job_that_ran_past_its_deadline_and_one_killed_for_memory():
    sn = snap(
        jobs=[job("slow", reason="DeadlineExceeded"), job("hungry", reason="BackoffLimitExceeded")],
        pods=[jpod("hungry-1", "hungry", term_reason="OOMKilled", exit_code=137)],
        cronjobs=[],
    )
    out = {f.ref.split("/")[-1]: f for f in found(j.job_failed, sn)}
    assert "deadline" in out["slow"].title.lower() and "memory" in out["hungry"].cause


def test_finished_old_cron_owned_and_malformed_jobs_are_not_reported_here():
    sn = snap(
        jobs=[
            job("ok", complete=True),
            job("old", reason="BackoffLimitExceeded", finished=200000),
            job("nightly-1", reason="BackoffLimitExceeded", cron="nightly"),
            {"metadata": {"name": "x"}},
            {"metadata": None, "spec": None, "status": None},
        ],
        pods=[],
        cronjobs=[{"metadata": {"name": "nightly", "namespace": "batch"}}],
    )
    assert found(j.job_failed, sn) == []


def test_many_jobs_failing_the_same_way_are_one_finding():
    jobs = [job(f"etl-{i}", reason="BackoffLimitExceeded") for i in range(6)]
    pods = [jpod(f"etl-{i}-x", f"etl-{i}") for i in range(6)]
    out = found(j.job_failed, snap(jobs=jobs, pods=pods, cronjobs=[]))
    assert len(out) == 1 and out[0].title.startswith("6 Jobs") and len(out[0].evidence) <= 5


# ── Jobs that keep failing ───────────────────────────────────────────────────


def test_a_job_that_keeps_failing_and_taking_nodes_with_it():
    pods = [
        jpod(
            "reindex-a",
            "reindex",
            reason="Evicted",
            message="The node was low on resource: memory.",
            node="n1",
            term_reason="Error",
        ),
        jpod("reindex-b", "reindex", reason="Evicted", message="The node was low on resource: memory.", node="n2"),
        jpod("reindex-c", "reindex", term_reason="OOMKilled", exit_code=137, node="n3"),
        jpod("reindex-d", "reindex", phase="Running", node="n3"),
    ]
    nodes = [node("n1", ready=False), node("n2", ready=False), node("n3", pressure="MemoryPressure")]
    sn = snap(jobs=[job("reindex", failed=3, active=1, memory_limit=False)], pods=pods, nodes=nodes)
    (f,) = found(j.job_runaway, sn)
    assert (f.severity, f.ref) == ("broken", "batch/job/reindex")
    assert "3 nodes" in f.title and "no memory limit" in f.cause and "describe job reindex" in f.command


def test_a_job_failing_on_one_healthy_node_is_retrying_not_runaway():
    pods = [jpod(f"etl-{i}", "etl", node="n1") for i in range(4)] + [jpod("etl-run", "etl", phase="Running")]
    sn = snap(jobs=[job("etl", failed=4, active=1)], pods=pods, nodes=[node("n1")])
    assert found(j.job_runaway, sn) == []
    (f,) = found(j.job_retrying, sn)
    assert f.severity == "at_risk" and "failed 4 times" in f.title and "6" in f.title


def test_jobs_that_retried_once_or_finished_are_silent():
    sn = snap(
        jobs=[job("a", failed=1, active=1), job("b", failed=5, complete=True), job("c", failed=2, backoff=2, active=1)],
        pods=[],
        nodes=[],
    )
    assert found(j.job_retrying, sn) == [] and found(j.job_runaway, sn) == []


# ── CronJobs ─────────────────────────────────────────────────────────────────


def cron(
    name="nightly",
    ns="batch",
    schedule="0 3 * * *",
    last=None,
    suspend=False,
    policy=None,
    active=None,
    age=864000,
    tz=None,
    success=None,
    deadline=None,
):
    sp = {
        "schedule": schedule,
        "suspend": suspend,
        **({"concurrencyPolicy": policy} if policy else {}),
        **({"timeZone": tz} if tz else {}),
        **({"startingDeadlineSeconds": deadline} if deadline else {}),
    }
    st = {}
    if last is not None:
        st["lastScheduleTime"] = at(last)
    if success is not None:
        st["lastSuccessfulTime"] = at(success)
    if active:
        st["active"] = [{"kind": "Job", "name": a, "namespace": ns} for a in active]
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": at(age)}, "spec": sp, "status": st}


def cev(name, reason, message, ns="batch"):
    return {
        "involvedObject": {"kind": "CronJob", "name": name, "namespace": ns},
        "reason": reason,
        "message": message,
        "type": "Warning",
        "lastTimestamp": at(60),
    }


def test_a_cronjob_blocked_by_a_run_that_never_finished():
    stuck = job("nightly-111", cron="nightly", active=1, age=33 * 3600, start=33 * 3600)
    sn = snap(
        cronjobs=[cron(last=33 * 3600, policy="Forbid", active=["nightly-111"])], jobs=[stuck], pods=[], events=[]
    )
    (f,) = found(j.cronjob_missing_schedule, sn)
    assert (f.severity, f.ref) == ("at_risk", "batch/cronjob/nightly")
    assert "nightly-111" in f.cause and "Forbid" in f.cause and "33 h" in " ".join(f.evidence)


def test_a_cronjob_that_missed_its_schedule_with_no_explanation_is_at_risk_and_says_likely():
    sn = snap(cronjobs=[cron(schedule="*/5 * * * *", last=3600)], jobs=[], pods=[], events=[])
    (f,) = found(j.cronjob_missing_schedule, sn)
    assert f.severity == "at_risk" and "likely" in f.cause and "kube-controller-manager" in f.cause


def test_a_schedule_that_cannot_be_parsed():
    sn = snap(
        cronjobs=[cron(schedule="every day", last=None)],
        jobs=[],
        pods=[],
        events=[cev("nightly", "UnparseableSchedule", "unparseable schedule: every day")],
    )
    (f,) = found(j.cronjob_missing_schedule, sn)
    assert f.severity == "broken" and "unparseable" in " ".join(f.evidence)


def test_cronjobs_on_time_suspended_new_or_in_another_timezone_are_silent():
    ok = [
        cron("a", schedule="*/5 * * * *", last=300),
        cron("b", last=9 * 3600),
        cron("c", suspend=True, last=40 * 3600),
        cron("d", schedule="*/5 * * * *", age=100),
        cron("e", schedule="0 3 * * *", last=3600),
        cron("f", schedule="@hourly", last=3600),
        cron("g", schedule="0 9 * * 1-5", last=3 * 3600, tz="Europe/London"),
    ]
    sn = snap(cronjobs=ok + [{"metadata": {"name": "nospec", "namespace": "batch"}}], jobs=[], pods=[], events=[])
    assert found(j.cronjob_missing_schedule, sn) == []


def test_the_cron_reader_knows_lists_ranges_steps_names_and_macros():
    t = ts("2026-12-18T12:00:00Z")
    nxt = lambda s: j.next_run(s, t, "UTC") - t  # noqa: E731
    assert nxt("*/5 * * * *") == 300 and nxt("30 12 * * *") == 1800 and nxt("@hourly") == 3600
    assert nxt("0 0 * * MON") == 3 * 86400 - 12 * 3600 and nxt("0 9 1,15 * *") == 13 * 86400 + 21 * 3600
    assert j.next_run("0 0 31 2 *", t, "UTC") is None and j.next_run("nonsense", t, "UTC") is None
    assert j.next_run("0 9 * * 1-5", t, "UTC") == ts("2026-12-21T09:00:00Z")


def test_a_cronjob_suspended_for_a_long_time_is_a_notice():
    sn = snap(
        cronjobs=[
            cron("old", suspend=True, last=40 * 86400),
            cron("recent", suspend=True, last=2 * 86400),
            cron("never", suspend=True, last=None, age=30 * 86400),
        ]
    )
    out = {f.ref.split("/")[-1]: f for f in found(j.cronjob_suspended_long, sn)}
    assert set(out) == {"old", "never"} and out["old"].severity == "notice" and "40 days" in out["old"].title


def test_runs_piling_up_because_concurrency_policy_allows_it():
    jobs = [job(f"sync-{i}", cron="sync", active=1, age=(5 - i) * 3600, start=(5 - i) * 3600) for i in range(5)]
    pods = [
        jpod(
            "sync-0-x", "sync-0", phase="Pending", waiting={"reason": "ImagePullBackOff", "message": "pull"}, node="n1"
        )
    ]
    sn = snap(
        cronjobs=[cron("sync", schedule="0 * * * *", last=300, active=[f"sync-{i}" for i in range(5)])],
        jobs=jobs,
        pods=pods,
    )
    (f,) = found(j.cronjob_piling_up, sn)
    assert (f.severity, f.ref) == ("at_risk", "batch/cronjob/sync") and "5 runs" in f.title and "Allow" in f.title
    assert "pulled" in f.cause or "image" in f.cause
    forbid = snap(cronjobs=[cron("sync", policy="Forbid", active=["sync-0"])], jobs=jobs[:1])
    assert found(j.cronjob_piling_up, forbid) == []
    two = snap(cronjobs=[cron("sync")], jobs=jobs[:2])
    assert found(j.cronjob_piling_up, two) == []


def test_a_cronjob_whose_last_runs_all_failed():
    jobs = [
        job(
            f"nightly-{i}",
            cron="nightly",
            failed=7,
            reason="BackoffLimitExceeded",
            age=(4 - i) * 86400,
            finished=(4 - i) * 86400 - 600,
        )
        for i in range(3)
    ]
    sn = snap(cronjobs=[cron(last=86400)], jobs=jobs, pods=[jpod("nightly-2-x", "nightly-2")])
    (f,) = found(j.cronjob_runs_failing, sn)
    assert (f.severity, f.ref) == ("broken", "batch/cronjob/nightly") and "last 3 runs" in f.title


def test_one_failed_run_is_a_notice_and_a_later_success_clears_it():
    bad = job(
        "nightly-1", cron="nightly", failed=7, reason="BackoffLimitExceeded", age=2 * 86400, finished=2 * 86400 - 600
    )
    good = job("nightly-0", cron="nightly", succeeded=1, complete=True, age=3 * 86400, finished=3 * 86400 - 600)
    (f,) = found(j.cronjob_runs_failing, snap(cronjobs=[cron(last=2 * 86400)], jobs=[good, bad], pods=[]))
    assert f.severity == "notice" and "last run" in f.title
    later = job("nightly-2", cron="nightly", succeeded=1, complete=True, age=86400, finished=86400 - 600)
    assert found(j.cronjob_runs_failing, snap(cronjobs=[cron(last=86400)], jobs=[good, bad, later], pods=[])) == []
    assert found(j.cronjob_runs_failing, snap(cronjobs=[cron(suspend=True, last=2 * 86400)], jobs=[bad], pods=[])) == []


# ── HorizontalPodAutoscalers ─────────────────────────────────────────────────


def hpa(
    name="web",
    ns="shop",
    cur=3,
    mx=10,
    active=True,
    reason="ValidMetricFound",
    message="ok",
    limited=None,
    age=7200,
    since=3600,
    metrics=None,
    desired=None,
):
    conds = [
        {"type": "AbleToScale", "status": "True", "reason": "ReadyForNewScale", "lastTransitionTime": at(since)},
        {
            "type": "ScalingActive",
            "status": "True" if active else "False",
            "reason": reason,
            "message": message,
            "lastTransitionTime": at(since),
        },
    ]
    if limited:
        conds.append(
            {
                "type": "ScalingLimited",
                "status": "True",
                "reason": limited,
                "message": "the desired replica count is more than the maximum replica count",
                "lastTransitionTime": at(since),
            }
        )
    return {
        "metadata": {"name": name, "namespace": ns, "creationTimestamp": at(age)},
        "spec": {
            "scaleTargetRef": {"kind": "Deployment", "name": name},
            "minReplicas": 2,
            "maxReplicas": mx,
            "metrics": [
                {
                    "type": "Resource",
                    "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}},
                }
            ],
        },
        "status": {
            "currentReplicas": cur,
            "desiredReplicas": desired or cur,
            "conditions": conds,
            "currentMetrics": metrics if metrics is not None else [],
        },
    }


MISSING = "failed to get cpu utilization: missing request for cpu in container sidecar of Pod web-6d9-abc"
NOAPI = (
    "failed to get cpu utilization: unable to get metrics for resource cpu: unable to fetch metrics from resource "
    "metrics API: the server is currently unable to handle the request (get pods.metrics.k8s.io)"
)


def apiservice(name, ok=True, message="all checks passed"):
    return {
        "metadata": {"name": name},
        "status": {
            "conditions": [
                {
                    "type": "Available",
                    "status": "True" if ok else "False",
                    "reason": "Passed" if ok else "FailedDiscoveryCheck",
                    "message": message,
                }
            ]
        },
    }


def test_an_autoscaler_that_cannot_read_metrics_because_a_container_has_no_request():
    sn = snap(
        horizontalpodautoscalers=[hpa(active=False, reason="FailedGetResourceMetric", message=MISSING)],
        apiservices=[apiservice("v1beta1.metrics.k8s.io")],
        pods=[],
    )
    (f,) = found(j.hpa_cannot_read_metrics, sn)
    assert (f.severity, f.ref) == ("at_risk", "shop/horizontalpodautoscaler/web")
    assert "no cpu request" in f.title and "sidecar" in f.cause and "requests" in f.next_step


def test_autoscalers_blocked_by_metrics_server_are_one_finding_naming_it():
    hs = [hpa(n, active=False, reason="FailedGetResourceMetric", message=NOAPI) for n in ("a", "b")]
    sn = snap(
        horizontalpodautoscalers=hs,
        pods=[],
        apiservices=[
            apiservice(
                "v1beta1.metrics.k8s.io",
                ok=False,
                message=(
                    "failing or missing response from https://10.0.0.5:4443/apis/metrics.k8s.io/v1beta1: bad "
                    "status from ...: 503"
                ),
            )
        ],
    )
    (f,) = found(j.hpa_cannot_read_metrics, sn)
    assert "2 HorizontalPodAutoscalers" in f.title and "metrics-server" in f.title
    assert "v1beta1.metrics.k8s.io" in " ".join(f.evidence) and "503" in " ".join(f.evidence)


def test_an_autoscaler_that_scaled_to_its_maximum_and_cannot_read_metrics_cannot_come_back_down():
    h = hpa(cur=100, mx=100, active=False, reason="FailedGetResourceMetric", message=NOAPI)
    ms = {
        "metadata": {"name": "metrics-server-5d", "namespace": "kube-system"},
        "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
    }
    (f,) = found(
        j.hpa_cannot_read_metrics,
        snap(horizontalpodautoscalers=[h], pods=[ms], apiservices=[apiservice("v1beta1.metrics.k8s.io")]),
    )
    assert "maxReplicas 100" in f.cause and "scale back down" in f.cause


def test_autoscalers_that_work_are_new_or_scaled_to_zero_are_silent():
    ok = hpa()
    fresh = hpa("fresh", active=False, reason="FailedGetResourceMetric", message=NOAPI, since=120)
    zero = hpa(
        "zero",
        active=False,
        reason="ScalingDisabled",
        message="scaling is disabled since the replica count of the target is zero",
    )
    sn = snap(
        horizontalpodautoscalers=[ok, fresh, zero, {"metadata": {"name": "bare", "namespace": "shop"}}],
        pods=[],
        apiservices=[],
    )
    assert found(j.hpa_cannot_read_metrics, sn) == []


def test_an_autoscaler_pinned_at_its_maximum_while_still_over_target():
    m = [{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 180}}}]
    h = hpa(cur=10, mx=10, limited="TooManyReplicas", metrics=m, desired=10)
    (f,) = found(j.hpa_pinned_at_max, snap(horizontalpodautoscalers=[h, hpa("fine", cur=4, limited=None)]))
    assert (f.severity, f.ref) == ("at_risk", "shop/horizontalpodautoscaler/web")
    assert "180%" in " ".join(f.evidence) and "70%" in " ".join(f.evidence) and "maximum of 10" in f.title
    brief = hpa("blip", cur=10, mx=10, limited="TooManyReplicas", since=100)
    assert found(j.hpa_pinned_at_max, snap(horizontalpodautoscalers=[brief])) == []


# ── real outages ─────────────────────────────────────────────────────────────


def test_outage_universe():
    """A reindex Job took every node it ran on down, and Kubernetes put it on the next. The API shows the Job's side:
    pods Evicted or OOMKilled on several nodes, nodes under pressure or Unknown, and a pod template with no memory
    limit. Which node ran out of what is the nodes' side, and not this check's."""
    pods = [
        jpod(f"reindex-{i}", "reindex", reason="Evicted", message="The node was low on resource: memory.", node=f"n{i}")
        for i in range(1, 4)
    ] + [jpod("reindex-run", "reindex", phase="Running", node="n4")]
    nodes = [node("n1", ready=False), node("n2", ready=False), node("n3", pressure="MemoryPressure"), node("n4")]
    (f,) = found(
        j.job_runaway, snap(jobs=[job("reindex", failed=3, active=1, memory_limit=False)], pods=pods, nodes=nodes)
    )
    assert f.severity == "broken" and "no memory limit" in f.cause and "n1" in " ".join(f.evidence)
    # restartPolicy: Never applies to the pod, not the Job: the Job controller creates a new pod after each failure,
    # and the Job's own status shows it
    assert "failed" in " ".join(f.evidence)


def test_outage_loveholidays():
    """After the upgrade the CPU autoscalers stopped getting CPU readings and scaled to their ceiling. Two ReplicaSets
    staying active (rollouts) and the autoscaler side (here) are visible; the managed instance group and the upgrade
    operation live in the cloud and are not."""
    stuck = hpa(
        "checkout",
        cur=100,
        mx=100,
        active=False,
        reason="FailedGetResourceMetric",
        message="failed to get cpu utilization: did not receive metrics for any ready pods",
    )
    pinned = hpa(
        "search",
        cur=40,
        mx=40,
        limited="TooManyReplicas",
        desired=40,
        metrics=[{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 95}}}],
    )
    sn = snap(horizontalpodautoscalers=[stuck, pinned], pods=[], apiservices=[apiservice("v1beta1.metrics.k8s.io")])
    (a,) = found(j.hpa_cannot_read_metrics, sn)
    (b,) = found(j.hpa_pinned_at_max, sn)
    assert a.severity == b.severity == "at_risk" and "scale back down" in a.cause and "maximum of 40" in b.title


def _mine(module):
    from backend.harness.checks import base

    return [c.fn for c in base._CHECKS.values() if c.fn.__module__ == module.__name__]


def test_a_healthy_cluster_gets_no_finding_at_all():
    """Finished Jobs, a CronJob on time with its runs complete, a suspended-for-a-day CronJob, a working autoscaler."""
    done = [job("nightly-1", cron="nightly", succeeded=1, complete=True, age=9 * 3600, finished=9 * 3600 - 300)]
    healthy = snap(
        jobs=[job("migrate", complete=True), *done],
        cronjobs=[cron(last=9 * 3600, success=9 * 3600), cron("paused", suspend=True, last=86400)],
        pods=[jpod("migrate-x", "migrate", phase="Succeeded", exit_code=0)],
        nodes=[node("n1")],
        events=[],
        horizontalpodautoscalers=[
            hpa(metrics=[{"type": "Resource", "resource": {"name": "cpu", "current": {"averageUtilization": 40}}}])
        ],
        apiservices=[apiservice("v1beta1.metrics.k8s.io")],
    )
    for fn in _mine(j):
        assert found(fn, healthy) == [], fn.__name__


def test_every_job_check_survives_null_and_missing_fields():
    from backend.harness.checks import base

    junk = [
        {},
        {"metadata": None, "spec": None, "status": None},
        {
            "metadata": {"name": None, "ownerReferences": None, "creationTimestamp": None},
            "spec": {"template": None, "schedule": None, "scaleTargetRef": None, "metrics": None},
            "status": {"conditions": None, "active": None, "currentMetrics": None, "containerStatuses": None},
        },
    ]
    everything = Snapshot(objects={k: junk for k in base.RESOURCES}, now=NOW)
    for fn in _mine(j):
        assert isinstance(found(fn, everything), list) and found(fn, Snapshot(now=NOW)) == [], fn.__name__


def test_a_cronjob_that_has_never_run_is_only_late_after_a_day():
    new = snap(cronjobs=[cron(schedule="*/5 * * * *", last=None, age=3600)], jobs=[], pods=[], events=[])
    assert found(j.cronjob_missing_schedule, new) == []
    old = snap(cronjobs=[cron(schedule="*/5 * * * *", last=None, age=3 * 86400)], jobs=[], pods=[], events=[])
    assert len(found(j.cronjob_missing_schedule, old)) == 1


# ── review fixes ─────────────────────────────────────────────────────────────


def test_a_healthy_parallel_job_during_a_zone_outage_is_not_runaway():
    zone = [node(f"a{i}", ready=False) for i in range(6)] + [node(f"b{i}") for i in range(6)]
    pods = [jpod(f"etl-{i}", "etl", phase="Running", node=f"a{i}") for i in range(6)]
    pods += [jpod(f"etl-b{i}", "etl", phase="Running", node=f"b{i}") for i in range(6)]
    sn = snap(jobs=[job("etl", failed=0, active=12)], pods=pods, nodes=zone)
    assert found(j.job_runaway, sn) == []


def test_a_job_killed_on_one_bad_node_only_is_not_runaway():
    killed = [jpod(f"etl-{i}", "etl", term_reason="OOMKilled", exit_code=137, node="n2") for i in range(3)]
    sn = snap(
        jobs=[job("etl", failed=3, active=1)],
        pods=killed + [jpod("etl-run", "etl", phase="Running", node="n1")],
        nodes=[node("n1", ready=False), node("n2", pressure="MemoryPressure")],
    )
    assert found(j.job_runaway, sn) == []


def test_a_failed_job_is_at_risk_at_first_and_a_notice_later_or_once_a_later_run_worked():
    fresh = job("migrate-1", reason="BackoffLimitExceeded", finished=600)
    older = job("migrate-1", reason="BackoffLimitExceeded", finished=7200)
    assert found(j.job_failed, snap(jobs=[fresh], pods=[], cronjobs=[]))[0].severity == "at_risk"
    assert found(j.job_failed, snap(jobs=[older], pods=[], cronjobs=[]))[0].severity == "notice"
    retry = job("migrate-2", complete=True, age=3000, finished=2000)
    assert found(j.job_failed, snap(jobs=[fresh, retry], pods=[], cronjobs=[]))[0].severity == "notice"


def test_a_termination_message_is_not_quoted_where_the_reason_is_enough():
    p = jpod("mig-1", "mig")
    p["status"]["containerStatuses"][0]["state"]["terminated"]["message"] = (
        "connect postgres://app:hunter2secret@db:5432/x failed"
    )
    (f,) = found(j.job_failed, snap(jobs=[job("mig", reason="BackoffLimitExceeded")], pods=[p], cronjobs=[]))
    assert "hunter2" not in " ".join(f.evidence) + f.title + f.cause and "exit code 1" in " ".join(f.evidence)


def test_a_cronjob_resumed_after_a_long_pause_is_not_late_for_runs_the_controller_skips():
    long_ago = 33 * 86400 + 9 * 3600  # 15 Nov 03:00, a Sunday
    sn = snap(cronjobs=[cron("weekly", schedule="0 3 * * 0", last=long_ago, deadline=60)], jobs=[], pods=[], events=[])
    assert found(j.cronjob_missing_schedule, sn) == []
    nightly = cron(last=2 * 86400 + 9 * 3600, deadline=600)  # yesterday's run done; today's was missed for good
    assert found(j.cronjob_missing_schedule, snap(cronjobs=[nightly], jobs=[], pods=[], events=[])) == []


def test_only_the_latest_due_time_counts_but_a_stopped_frequent_schedule_is_still_found():
    old = cron(last=3 * 86400 + 9 * 3600)
    (f,) = found(j.cronjob_missing_schedule, snap(cronjobs=[old], jobs=[], pods=[], events=[]))
    assert "9 h" in f.title or "540 min" in f.title
    stopped = cron(schedule="*/5 * * * *", last=3300)
    assert len(found(j.cronjob_missing_schedule, snap(cronjobs=[stopped], jobs=[], pods=[], events=[]))) == 1
    assert j.prev_run("0 3 * * *", NOW, "UTC") == ts("2026-12-18T03:00:00Z")
    assert j.prev_run("*/5 * * * *", NOW, "UTC") == NOW and j.prev_run("0 0 31 2 *", NOW, "UTC") is None


def test_a_forbid_cronjob_with_a_slow_run_is_at_risk_until_several_runs_are_missed():
    slow = job("h-1", cron="h", active=1, age=75 * 60, start=75 * 60)
    one = cron("h", schedule="45 * * * *", last=75 * 60, policy="Forbid", active=["h-1"])
    (f,) = found(j.cronjob_missing_schedule, snap(cronjobs=[one], jobs=[slow], pods=[], events=[]))
    assert f.severity == "at_risk"
    many = cron("h", schedule="*/5 * * * *", last=3600, policy="Forbid", active=["h-1"])
    (g,) = found(j.cronjob_missing_schedule, snap(cronjobs=[many], jobs=[slow], pods=[], events=[]))
    assert g.severity == "broken"


def test_the_controllers_own_event_reasons_are_recognised():
    for reason in ("UnknownTimeZone", "InvalidSchedule", "UnParseableCronJobSchedule", "UnparseableSchedule"):
        sn = snap(
            cronjobs=[cron(schedule="0 3 * * *", last=None)], jobs=[], pods=[], events=[cev("nightly", reason, "bad")]
        )
        (f,) = found(j.cronjob_missing_schedule, sn)
        assert f.severity == "broken", reason


def test_the_schedule_check_needs_the_jobs_it_reasons_about():
    from backend.harness.checks import base

    assert "jobs" in base._CHECKS["cronjob_missing_schedule"].needs


def test_an_autoscaler_whose_target_is_gone_says_so():
    h = hpa()
    h["status"]["conditions"][0] = {
        "type": "AbleToScale",
        "status": "False",
        "reason": "FailedGetScale",
        "lastTransitionTime": at(7200),
        "message": 'the HPA controller was unable to get the target\'s current scale: deployments.apps "gone" '
        "not found",
    }
    (f,) = found(j.hpa_cannot_read_metrics, snap(horizontalpodautoscalers=[h], pods=[], apiservices=[]))
    assert "cannot find" in f.title and "gone" in " ".join(f.evidence) and f.severity == "at_risk"
    fresh = hpa()
    fresh["status"]["conditions"][0] = {**h["status"]["conditions"][0], "lastTransitionTime": at(60)}
    assert found(j.hpa_cannot_read_metrics, snap(horizontalpodautoscalers=[fresh], pods=[], apiservices=[])) == []


def test_a_pinned_autoscaler_does_not_claim_requests_are_failing():
    h = hpa(cur=10, mx=10, limited="TooManyReplicas", desired=10)
    (f,) = found(j.hpa_pinned_at_max, snap(horizontalpodautoscalers=[h]))
    assert "may be" in f.cause and "are slow or failing" not in f.cause


def test_job_findings_say_what_they_explain_and_whose_they_are():
    from backend.harness.checks import base

    pods = [jpod(f"report-{i}", "report") for i in range(3)]
    (f,) = found(j.job_failed, snap(jobs=[job(failed=7, reason="BackoffLimitExceeded")], pods=pods, cronjobs=[]))
    assert f.covers == {f"batch/pod/report-{i}" for i in range(3)} and f.namespaces == ["batch"]
    rank = {n: c.rank for n, c in base._CHECKS.items()}
    assert rank["job_runaway"] == 15 and rank["job_failed"] == rank["hpa_cannot_read_metrics"] == 70
    killed = [
        jpod(f"reindex-{i}", "reindex", reason="Evicted", message="low on memory", node=f"n{i}") for i in range(1, 4)
    ]
    nodes = [node("n1", ready=False), node("n2", ready=False), node("n3", pressure="MemoryPressure")]
    (r,) = found(
        j.job_runaway, snap(jobs=[job("reindex", failed=3, active=1, memory_limit=False)], pods=killed, nodes=nodes)
    )
    assert r.covers == {f"batch/pod/reindex-{i}" for i in range(1, 4)} and r.namespaces == ["batch"]
    hpa_ = hpa(active=False, reason="FailedGetResourceMetric", message=MISSING)
    (h,) = found(j.hpa_cannot_read_metrics, snap(horizontalpodautoscalers=[hpa_], pods=[], apiservices=[]))
    assert h.namespaces == ["shop"]
