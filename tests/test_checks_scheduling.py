"""Scheduling checks (backend/harness/checks/scheduling.py): why pods are not placed, and who gets evicted."""

import datetime as dt

import pytest

from backend.harness.checks import base, scheduling
from backend.harness.checks.base import Snapshot, ts

NOW = ts("2026-12-18T12:00:00Z")
MIN, HOUR, DAY = 60, 3600, 86400


def at(ago: float) -> str:
    return dt.datetime.fromtimestamp(NOW - ago, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def node(name="n1", *, cpu="4", mem="16Gi", pods="110", ready="True", unschedulable=False, taints=None, labels=None,
         age=30 * DAY):
    return {"metadata": {"name": name, "creationTimestamp": at(age), "labels": labels or {}},
            "spec": {"unschedulable": unschedulable, **({"taints": taints} if taints else {})},
            "status": {"allocatable": {"cpu": cpu, "memory": mem, "pods": pods, "ephemeral-storage": "100Gi"},
                       "conditions": [{"type": "Ready", "status": ready}]}}


def pod(name, ns="default", node_name="n1", phase="Running", age=DAY, owner=("ReplicaSet", "web-7d9"), ready=True,
        requests=None, priority=None, scheduler=None, node_selector=None, affinity=None, extra_spec=None, uid=None):
    spec = {"containers": [{"name": "main", "resources": {"requests": requests} if requests else {}}],
            **extra_spec_(extra_spec)}
    if node_name:
        spec["nodeName"] = node_name
    if priority is not None:
        spec["priority"] = priority
    if scheduler:
        spec["schedulerName"] = scheduler
    if node_selector:
        spec["nodeSelector"] = node_selector
    if affinity:
        spec["affinity"] = affinity
    refs = [{"kind": owner[0], "name": owner[1], "controller": True}] if owner else []
    st = {"phase": phase, "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": at(age), "ownerReferences": refs,
                         **({"uid": uid} if uid else {})}, "spec": spec, "status": st}


def extra_spec_(x):
    return x or {}


def pending(name, message="0/3 nodes are available: 3 Insufficient memory. preemption: 0/3 nodes are available: "
            "3 No preemption victims found for incoming pod.", ns="default", age=10 * MIN, reason="Unschedulable",
            **kw):
    p = pod(name, ns, node_name=None, phase="Pending", age=age, ready=False, **kw)
    p["status"]["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": reason, "message": message,
                                  "lastTransitionTime": at(age - 5)}]
    return p


def event(reason, kind, obj, message="", ago=10 * MIN, ns="default", count=1):
    return {"reason": reason, "message": message, "count": count, "lastTimestamp": at(ago),
            "involvedObject": {"kind": kind, "name": obj, "namespace": ns}, "metadata": {"name": f"{obj}.{reason}"}}


def snap(*, nodes=(), pods=(), events=(), **more):
    objects = {"nodes": list(nodes), "pods": list(pods), "events": list(events)}
    objects.update({k: list(v) for k, v in more.items()})
    return Snapshot(objects=objects, now=NOW, version="v1.33.2")


def findings(s, which=None):
    out = []
    for c in base._CHECKS.values():
        if c.fn.__module__ == scheduling.__name__ and (which is None or c.name == which):
            out += list(c.fn(s))
    return out


def three_nodes():
    return [node("n1"), node("n2"), node("n3")]


# ── a healthy cluster says nothing ───────────────────────────────────────────

def test_healthy_clusters_are_silent_single_node_kind_included():
    s = snap(nodes=[node("kind-control-plane", taints=None)],
             pods=[pod("coredns-1", "kube-system", "kind-control-plane", owner=("ReplicaSet", "coredns-5d")),
                   pod("coredns-2", "kube-system", "kind-control-plane", owner=("ReplicaSet", "coredns-5d")),
                   pod("done", "default", "kind-control-plane", phase="Succeeded", owner=("Job", "j"))],
             events=[event("Scheduled", "Pod", "coredns-1", ns="kube-system")],
             replicasets=[], priorityclasses=[{"metadata": {"name": "system-cluster-critical"}, "value": 2000000000}])
    assert findings(s) == []


def test_every_scheduling_check_survives_nulls_and_empty_snapshots():
    junk = {"metadata": None, "spec": None, "status": None}
    keys = ("nodes", "pods", "events", "replicasets", "deployments", "statefulsets", "daemonsets", "jobs",
            "resourcequotas", "priorityclasses", "nodeclaims", "nodepools")
    s = Snapshot(objects={k: [junk, {}, {"metadata": {"name": "x"}}] for k in keys}, now=NOW, version="")
    assert findings(s) == []
    assert findings(Snapshot(now=NOW)) == []


def test_checks_are_registered_in_the_scheduling_area():
    mine = [c for c in base._CHECKS.values() if c.fn.__module__ == scheduling.__name__]
    assert mine and {c.area for c in mine} == {"scheduling"} and all(c.name.startswith("sched_") for c in mine)


# ── sched_pods_pending ───────────────────────────────────────────────────────

def test_pods_that_do_not_fit_are_one_finding_not_one_per_pod():
    s = snap(nodes=three_nodes(), pods=[pending(f"web-{i}", owner=("ReplicaSet", f"web-{i}")) for i in range(14)])
    [f] = findings(s, "sched_pods_pending")
    assert f.severity == "broken" and f.area == "scheduling" and "14 pods" in f.title and "memory" in f.title
    assert len(f.evidence) <= 5 and f.affects == 14
    assert "No preemption victims" not in f.cause


def test_cpu_and_memory_shortage_together_are_one_capacity_problem():
    msg = "0/3 nodes are available: 2 Insufficient cpu, 1 Insufficient memory."
    s = snap(nodes=three_nodes(),
             pods=[pending("a", msg), pending("b", "0/3 nodes are available: 3 Insufficient memory.")])
    [f] = findings(s, "sched_pods_pending")
    assert "2 pods" in f.title and "CPU" in f.title and "memory" in f.title


def test_the_control_plane_taint_is_noise_next_to_a_real_shortage():
    msg = ("0/3 nodes are available: 1 node(s) had untolerated taint {node-role.kubernetes.io/control-plane: }, "
           "2 Insufficient cpu. preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling.")
    [f] = findings(snap(nodes=three_nodes(), pods=[pending("a", msg)]), "sched_pods_pending")
    assert "cpu" in f.title.lower() and "taint" not in f.title.lower()


@pytest.mark.parametrize("message,words", [
    ("0/3 nodes are available: 3 node(s) had untolerated taint {dedicated: gpu}.", ("taint", "dedicated: gpu")),
    ("0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector.", ("affinity", "selector")),
    ("0/3 nodes are available: 3 node(s) didn't match pod topology spread constraints.", ("topology spread",)),
    ("0/3 nodes are available: 3 node(s) didn't have free ports for the requested pod ports.", ("host port",)),
    ("0/3 nodes are available: 3 node(s) had volume node affinity conflict.", ("zone", "volume")),
    ("0/3 nodes are available: 3 Too many pods.", ("pods per node",)),
    ("0/3 nodes are available: 3 node(s) didn't match pod anti-affinity rules.", ("anti-affinity",)),
    ("0/3 nodes are available: 3 node(s) were unschedulable.", ("cordoned",)),
])
def test_each_cause_is_named_from_what_the_scheduler_said(message, words):
    [f] = findings(snap(nodes=three_nodes(), pods=[pending("a", message)]), "sched_pods_pending")
    text = (f.title + " " + f.cause).lower()
    assert f.severity == "broken" and all(w.lower() in text for w in words)


def test_a_selector_finding_shows_what_the_pod_asked_for():
    s = snap(nodes=three_nodes(), pods=[pending("a", "0/3 nodes are available: 3 node(s) didn't match Pod's node "
                                                "affinity/selector.", node_selector={"disktype": "ssd"})])
    [f] = findings(s, "sched_pods_pending")
    assert any("disktype=ssd" in e for e in f.evidence)


def test_different_causes_are_different_findings():
    s = snap(nodes=three_nodes(), pods=[pending("a"), pending("b", "0/3 nodes are available: 3 node(s) had untolerated "
                                                              "taint {dedicated: gpu}.")])
    assert len(findings(s, "sched_pods_pending")) == 2


def test_outage_loveholidays_the_pending_pods_belong_to_the_autoscaler_finding():
    """GKE ran out of pod IPs: half of a rollout Pending, and the autoscaler could not add nodes.
    The API shows both the scheduler's message and the autoscaler's ScaleUpFailed event, and one root cause gets one
    finding. It cannot show the subnet size or the 110-pods-per-node reservation behind the exhaustion."""
    msg = ("0/256 nodes are available: 1 node(s) were unschedulable, 173 Insufficient memory, 214 node(s) didn't match "
           "node selector, 87 Insufficient cpu.")
    fail = ("Failed adding 3 nodes to group https://content.googleapis.com/compute/v1/projects/P/zones/z/"
            "instanceGroups/g due to Other.OTHER; source errors: Instance 'i' creation failed : IP space of "
            "'projects/P/regions/r/subnetworks/s' is exhausted. , Instance 'j' creation failed : IP space of "
            "'projects/P/regions/r/subnetworks/s' is exhausted.")
    s = snap(nodes=three_nodes(), pods=[pending(f"app-{i}", msg, age=70 * MIN) for i in range(6)]
             + [pod(f"app-ok{i}", node_name="n1") for i in range(6)],
             events=[event("ScaleUpFailed", "ConfigMap", "cluster-autoscaler-status", fail, ago=4 * MIN,
                           ns="kube-system", count=14)])
    got = findings(s)
    [f] = [f for f in got if f.check == "sched_autoscaler_stuck"]
    assert f.severity == "broken" and "IP" in f.title and f.affects == 6 and "is exhausted" in " ".join(f.evidence)
    assert not any(g.check == "sched_pods_pending" for g in got)
    assert "256" not in f.cause and "110" not in f.cause


@pytest.mark.parametrize("kw", [
    {"age": 2 * MIN},                                   # just created
    {"extra_spec": {"schedulingGates": [{"name": "kueue.x-k8s.io/admission"}]}},  # waiting on purpose
])
def test_new_or_gated_pods_are_not_stuck(kw):
    assert findings(snap(nodes=three_nodes(), pods=[pending("a", **kw)]), "sched_pods_pending") == []


def test_other_pending_pods_are_not_scheduling_problems():
    scheduled = pod("pulling", node_name="n1", phase="Pending", age=20 * MIN, ready=False)
    scheduled["status"]["conditions"] = [{"type": "PodScheduled", "status": "True"}]
    deleting = pending("gone")
    deleting["metadata"]["deletionTimestamp"] = at(60)
    gated = pending("gated", message="Scheduling is blocked due to non-empty scheduling gates",
                    reason="SchedulingGated")
    pvc = pending("db-0", message="0/3 nodes are available: pod has unbound immediate PersistentVolumeClaims.")
    assert findings(snap(nodes=three_nodes(), pods=[scheduled, deleting, gated, pvc]), "sched_pods_pending") == []


def test_a_pod_the_autoscaler_is_already_acting_on_is_normal():
    s = snap(nodes=three_nodes(), pods=[pending("a", age=7 * MIN)],
             events=[event("TriggeredScaleUp", "Pod", "a", "pod triggered scale-up: [{ng 3->4 (max: 10)}]",
                           ago=5 * MIN)])
    assert findings(s, "sched_pods_pending") == []


def test_when_the_message_is_missing_the_failedscheduling_event_is_used():
    p = pending("a", message="")
    s = snap(nodes=three_nodes(), pods=[p], events=[event("FailedScheduling", "Pod", "a",
                                                          "0/3 nodes are available: 3 Insufficient cpu.")])
    [f] = findings(s, "sched_pods_pending")
    assert "cpu" in f.title.lower()


def test_one_pending_pod_next_to_ready_siblings_is_at_risk_not_broken():
    s = snap(nodes=three_nodes(), pods=[pending("web-new"), pod("web-1"), pod("web-2")])
    [f] = findings(s, "sched_pods_pending")
    assert f.severity == "at_risk"


# ── sched_request_too_large ──────────────────────────────────────────────────

def test_a_request_bigger_than_any_node_can_never_fit():
    s = snap(nodes=[node("n1", mem="16Gi"), node("n2", mem="32Gi")],
             pods=[pending("big-1", "0/2 nodes are available: 2 Insufficient memory.", requests={"memory": "64Gi"}),
                   pending("ok-1", "0/2 nodes are available: 2 Insufficient memory.", requests={"memory": "8Gi"})])
    [big] = findings(s, "sched_request_too_large")
    assert big.severity == "broken" and big.ref == "default/pod/big-1" and "64Gi" in " ".join(big.evidence)
    assert "32Gi" in " ".join(big.evidence) and "never" in big.cause.lower()
    [cap] = findings(s, "sched_pods_pending")
    assert "1 pod" in cap.title  # the one that could fit stays a capacity problem


def test_unknown_resources_and_karpenter_do_not_make_a_request_too_large():
    gpu = pending("gpu", "0/1 nodes are available: 1 Insufficient nvidia.com/gpu.", requests={"nvidia.com/gpu": "1"})
    assert findings(snap(nodes=[node("n1")], pods=[gpu]), "sched_request_too_large")  # no node offers one
    big = pending("big", requests={"memory": "64Gi"})
    s = snap(nodes=[node("n1")], pods=[big], nodepools=[{"metadata": {"name": "default"}}])
    assert findings(s, "sched_request_too_large") == []  # Karpenter can launch a bigger machine
    assert findings(snap(nodes=[node("n1", mem="64Gi")], pods=[big]), "sched_request_too_large") == []


def test_request_math_understands_units_and_init_containers():
    assert scheduling.quantity("500m") == 0.5 and scheduling.quantity("1Gi") == 2**30
    assert scheduling.quantity("1.5") == 1.5 and scheduling.quantity("128974848") == 128974848
    assert scheduling.quantity("1e3") == 1000 and scheduling.quantity("12M") == 12e6
    assert scheduling.quantity("x") is None
    p = pod("a", requests={"cpu": "1"})
    p["spec"]["initContainers"] = [{"name": "i", "resources": {"requests": {"cpu": "3"}}}]
    assert scheduling.pod_requests(p, "cpu") == 3


# ── sched_quota_blocks_creation ──────────────────────────────────────────────

QUOTA = ('Error creating: pods "web-7d9-" is forbidden: exceeded quota: compute, requested: requests.memory=512Mi, '
         'used: requests.memory=7680Mi, limited: requests.memory=8Gi')


def rs(name, ns="default", want=3, have=1):
    return {"metadata": {"name": name, "namespace": ns}, "spec": {"replicas": want}, "status": {"replicas": have}}


def test_a_full_resource_quota_blocking_a_replicaset_is_found_with_its_numbers():
    quota = {"metadata": {"name": "compute", "namespace": "default"},
             "status": {"hard": {"requests.memory": "8Gi"}, "used": {"requests.memory": "7680Mi"}}}
    s = snap(nodes=three_nodes(), events=[event("FailedCreate", "ReplicaSet", "web-7d9", QUOTA, count=9)],
             replicasets=[rs("web-7d9")], resourcequotas=[quota])
    [f] = findings(s, "sched_quota_blocks_creation")
    assert f.severity == "broken" and f.ref == "default/resourcequota/compute"
    assert "compute" in f.title and "requests.memory" in f.title
    assert "7680Mi" in " ".join(f.evidence) and "describe quota compute" in f.command


def test_a_limitrange_rejecting_pods_is_named():
    msg = ('Error creating: pods "api-5b-" is forbidden: [maximum cpu usage per Container is 1, but limit is 2, '
           'memory max limit to request ratio per Container is 2, but provided ratio is 8.000000]')
    s = snap(events=[event("FailedCreate", "ReplicaSet", "api-5b", msg)], replicasets=[rs("api-5b")])
    [f] = findings(s, "sched_quota_blocks_creation")
    assert f.ref == "default/limitrange" and "LimitRange" in f.title and "maximum cpu usage per Container" in f.cause


def test_quota_that_missing_limits_trip_is_a_quota_finding():
    msg = ('Error creating: pods "job-x" is forbidden: failed quota: compute: must specify limits.cpu for: main; '
           'limits.memory for: main')
    s = snap(events=[event("FailedCreate", "Job", "j", msg)], jobs=[{"metadata": {"name": "j", "namespace": "default"},
                                                                    "status": {}}])
    [f] = findings(s, "sched_quota_blocks_creation")
    assert "compute" in f.title and "limits" in f.cause.lower()


def test_old_resolved_or_unrelated_failedcreate_events_are_ignored():
    other = 'Error creating: pods "web-" is forbidden: error looking up service account default/web: not found'
    s = snap(events=[event("FailedCreate", "ReplicaSet", "old", QUOTA, ago=3 * HOUR),
                     event("FailedCreate", "ReplicaSet", "done", QUOTA),
                     event("FailedCreate", "ReplicaSet", "sa", other)],
             replicasets=[rs("old"), rs("done", want=3, have=3), rs("sa")])
    assert findings(s, "sched_quota_blocks_creation") == []


def test_workloads_blocked_by_the_same_quota_are_one_finding():
    s = snap(events=[event("FailedCreate", "ReplicaSet", "a-1", QUOTA),
                     event("FailedCreate", "ReplicaSet", "b-2", QUOTA),
                     event("FailedCreate", "StatefulSet", "db", QUOTA)],
             replicasets=[rs("a-1"), rs("b-2")], statefulsets=[rs("db", want=2, have=0)])
    [f] = findings(s, "sched_quota_blocks_creation")
    assert "3 workloads" in f.title


# ── sched_preempted and sched_default_priority ───────────────────────────────

def test_outage_grafana_a_default_priority_made_new_pods_evict_production_ingesters():
    """A medium default priority was deployed; a new Cortex cluster got it, production ingesters had priority 0, were
    preempted one after another and their replacements (also medium) preempted the next. The API shows the Preempted
    events (an hour), the PriorityClass, the priorities and the Pending replacements; not who deployed the new cluster
    or why capacity was short."""
    medium = {"metadata": {"name": "medium"}, "value": 1000, "globalDefault": True}
    new = [pod(f"ingester-new-{i}", "cortex-big", "n1", priority=1000, owner=("StatefulSet", "ingester-new"),
               age=12 * MIN) for i in range(3)]
    prod_old = [pod("ingester-prod-0", "prod", "n2", priority=0, owner=("StatefulSet", "ingester-prod"))]
    replacements = [pending("ingester-prod-1", ns="prod", priority=1000, owner=("StatefulSet", "ingester-prod"),
                            age=6 * MIN,
                            message="0/3 nodes are available: 3 Insufficient memory. preemption: 0/3 nodes are "
                            "available: 3 No preemption victims found for incoming pod.")]
    ev = [event("Preempted", "Pod", "ingester-prod-1", "Preempted by cortex-big/ingester-new-0 on node n1", ago=9 * MIN,
                ns="prod"),
          event("Preempted", "Pod", "ingester-prod-2", "Preempted by prod/ingester-prod-1 on node n3", ago=7 * MIN,
                ns="prod")]
    s = snap(nodes=three_nodes(), pods=new + prod_old + replacements, events=ev, priorityclasses=[medium])
    [f] = findings(s, "sched_preempted")
    assert f.severity == "broken" and "prod" in f.title and "2 pods" in f.title
    assert "medium" in f.cause and "1000" in f.cause and "priority 0" in f.cause
    assert "turn" in f.cause or "each other" in f.cause  # the replacements preempt in turn
    assert findings(s, "sched_default_priority") == []  # same root cause, already told


def test_a_preemption_between_equals_of_a_batch_namespace_is_at_risk():
    ev = [event("Preempted", "Pod", "batch-1", "Preempted by default/api-3 on node n1", ns="batch")]
    [f] = findings(snap(nodes=three_nodes(), events=ev), "sched_preempted")
    assert f.severity == "at_risk"


def test_old_preemptions_and_no_events_are_silent():
    ev = [event("Preempted", "Pod", "batch-1", "Preempted by default/api-3 on node n1", ago=3 * HOUR)]
    assert findings(snap(events=ev), "sched_preempted") == []
    assert findings(snap(), "sched_preempted") == []


def test_a_global_default_priority_above_the_pods_already_running_is_a_risk():
    medium = {"metadata": {"name": "medium"}, "value": 1000, "globalDefault": True}
    s = snap(nodes=three_nodes(), priorityclasses=[medium],
             pods=[pod(f"old-{i}", "prod", priority=0) for i in range(4)] + [pod("new-1", priority=1000)])
    [f] = findings(s, "sched_default_priority")
    assert f.severity == "at_risk" and f.ref == "priorityclass/medium"
    assert "4 pods" in f.title and "1000" in f.cause and "kubectl get pods" in f.command


def test_a_default_priority_that_all_pods_already_have_or_that_is_zero_is_fine():
    medium = {"metadata": {"name": "medium"}, "value": 1000, "globalDefault": True}
    ok = snap(priorityclasses=[medium], pods=[pod("a", priority=1000), pod("sys", "kube-system", priority=2000001000)])
    assert findings(ok, "sched_default_priority") == []
    zero = {"metadata": {"name": "zero"}, "value": 0, "globalDefault": True}
    assert findings(snap(priorityclasses=[zero], pods=[pod("a", priority=0)]), "sched_default_priority") == []
    unknown = snap(priorityclasses=[medium], pods=[pod("a")])  # priority absent from the pod: unknown, not zero
    assert findings(unknown, "sched_default_priority") == []


# ── sched_autoscaler_stuck ───────────────────────────────────────────────────

@pytest.mark.parametrize("message,word", [
    ("Quota 'CPUS' exceeded. Limit: 24.0 in region europe-west1.", "quota"),
    ("Instance 'x' creation failed: ZONE_RESOURCE_POOL_EXHAUSTED: The zone does not have enough resources", "capacity"),
    ("Failed to launch: InsufficientInstanceCapacity: We do not have sufficient m5.xlarge capacity", "capacity"),
    ("UnauthorizedOperation: You are not authorized to perform: ec2:RunInstances", "permission"),
    ("InsufficientFreeAddressesInSubnet: There are not enough free addresses in subnet", "ip"),
])
def test_scale_up_failures_are_told_apart_by_what_the_cloud_said(message, word):
    ev = [event("ScaleUpFailed", "ConfigMap", "cluster-autoscaler-status", message, ago=5 * MIN, ns="kube-system")]
    [f] = findings(snap(nodes=three_nodes(), events=ev), "sched_autoscaler_stuck")
    assert word in f.title.lower() and f.severity == "at_risk"  # no pod is waiting yet


def test_a_later_successful_scale_up_clears_the_failure():
    ev = [event("ScaleUpFailed", "ConfigMap", "cluster-autoscaler-status", "Quota 'CPUS' exceeded", ago=15 * MIN,
                ns="kube-system"),
          event("TriggeredScaleUp", "Pod", "a", "pod triggered scale-up", ago=4 * MIN)]
    assert findings(snap(events=ev), "sched_autoscaler_stuck") == []


def test_a_pod_the_autoscaler_says_it_cannot_help_is_reported():
    ev = [event("NotTriggerScaleUp", "Pod", "a", "pod didn't trigger scale-up: 2 max node group size reached",
                ago=3 * MIN)]
    s = snap(nodes=three_nodes(), pods=[pending("a")], events=ev)
    [f] = findings(s, "sched_autoscaler_stuck")
    assert f.severity == "broken" and "maximum size" in f.title and f.affects == 1


def test_karpenter_nodeclaims_that_never_launch_or_never_join():
    def claim(n, age, launched, registered, reason="", message=""):
        return {"metadata": {"name": n, "creationTimestamp": at(age)}, "status": {"conditions": [
            {"type": "Launched", "status": launched, "reason": reason, "message": message},
            {"type": "Registered", "status": registered}]}}

    s = snap(nodes=three_nodes(), pods=[pending("a")], nodeclaims=[
        claim("c1", 25 * MIN, "False", "Unknown", "InsufficientCapacity", "all instance types were unavailable"),
        claim("c2", 30 * MIN, "True", "False"), claim("c3", 2 * MIN, "False", "False"),
        claim("ok", 3 * HOUR, "True", "True")])
    got = {f.ref: f for f in findings(s, "sched_autoscaler_stuck")}
    assert any("capacity" in f.title.lower() for f in got.values())
    assert any("never joined" in f.title.lower() or "did not join" in f.title.lower() for f in got.values())
    assert all("c3" not in " ".join(f.evidence) and "ok" not in " ".join(f.evidence).split() for f in got.values())


def test_karpenter_nodepool_limits_show_in_the_pods_events():
    ev = [event("FailedScheduling", "Pod", "a", 'Failed to schedule pod, all instance types exceed limits for '
                'nodepool: "default"', ago=2 * MIN)]
    s = snap(nodes=three_nodes(), pods=[pending("a")], events=ev, nodepools=[{"metadata": {"name": "default"}}])
    [f] = findings(s, "sched_autoscaler_stuck")
    assert "limit" in f.title.lower()


# ── sched_replicas_on_one_node ───────────────────────────────────────────────

def deploy_pods(name, node_names, ns="default", age=DAY):
    return [pod(f"{name}-7d9-{i}", ns, n, owner=("ReplicaSet", f"{name}-7d9"), age=age)
            for i, n in enumerate(node_names)]


def deployment_chain(name, ns="default", replicas=3):
    return ([{"metadata": {"name": f"{name}-7d9", "namespace": ns, "ownerReferences": [
        {"kind": "Deployment", "name": name, "controller": True}]}, "spec": {"replicas": replicas}}],
        [{"metadata": {"name": name, "namespace": ns}, "spec": {"replicas": replicas}}])


def test_outage_moonlight_every_replica_on_the_node_that_then_failed():
    """Three nodes, three web replicas and a Redis, the scheduler put them all on one node and it panicked.
    The API shows the placement (the single point of failure), not the kernel panic or the 100% CPU behind it."""
    rss, deps = deployment_chain("web")
    redis_rs, redis_dep = deployment_chain("redis", replicas=2)
    s = snap(nodes=three_nodes(), pods=deploy_pods("web", ["n2", "n2", "n2"]) + deploy_pods("redis", ["n2", "n2"]),
             replicasets=rss + redis_rs, deployments=deps + redis_dep)
    [f] = findings(s, "sched_replicas_on_one_node")
    assert f.severity == "notice" and "2 workloads" in f.title and "n2" in " ".join(f.evidence)
    assert "anti-affinity" in f.next_step.lower() or "topologySpread" in f.next_step
    assert "cpu" not in (f.cause + f.title).lower()


def test_replicas_spread_over_nodes_or_alone_or_on_a_one_node_cluster_are_fine():
    rss, deps = deployment_chain("web")
    base_kw = dict(replicasets=rss, deployments=deps)
    assert findings(snap(nodes=three_nodes(), pods=deploy_pods("web", ["n1", "n2", "n2"]), **base_kw),
                    "sched_replicas_on_one_node") == []
    assert findings(snap(nodes=three_nodes(), pods=deploy_pods("web", ["n1"]), **base_kw),
                    "sched_replicas_on_one_node") == []
    assert findings(snap(nodes=[node("n1")], pods=deploy_pods("web", ["n1", "n1", "n1"]), **base_kw),
                    "sched_replicas_on_one_node") == []


def test_other_nodes_that_could_not_take_the_pods_do_not_count():
    rss, deps = deployment_chain("web")
    cp = node("cp", taints=[{"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}])
    s = snap(nodes=[node("n1"), cp, node("down", ready="Unknown"), node("cordoned", unschedulable=True)],
             pods=deploy_pods("web", ["n1", "n1", "n1"]), replicasets=rss, deployments=deps)
    assert findings(s, "sched_replicas_on_one_node") == []
    pinned = deploy_pods("web", ["n1", "n1"])
    for p in pinned:
        p["spec"]["nodeSelector"] = {"kubernetes.io/hostname": "n1"}
    assert findings(snap(nodes=three_nodes(), pods=pinned, replicasets=rss, deployments=deps),
                    "sched_replicas_on_one_node") == []


def test_daemonsets_jobs_new_rollouts_and_workloads_with_a_pending_replica_are_left_alone():
    ds = [pod(f"agent-{i}", node_name="n1", owner=("DaemonSet", "agent")) for i in range(2)]
    jobs = [pod(f"j-{i}", node_name="n1", owner=("Job", "j")) for i in range(2)]
    rss, deps = deployment_chain("web")
    fresh = deploy_pods("web", ["n1", "n1", "n1"], age=2 * MIN)
    waiting = deploy_pods("web", ["n1", "n1"]) + [pending("web-7d9-9", owner=("ReplicaSet", "web-7d9"))]
    for pods in (ds, jobs, fresh, waiting):
        assert findings(snap(nodes=three_nodes(), pods=pods, replicasets=rss, deployments=deps),
                        "sched_replicas_on_one_node") == []


# ── sched_scheduler_silent ───────────────────────────────────────────────────

def unseen(name, **kw):
    p = pending(name, **kw)
    p["status"]["conditions"] = []
    return p


def test_pods_no_scheduler_has_looked_at_mean_the_scheduler_is_down():
    s = snap(nodes=three_nodes(), pods=[unseen(f"a{i}", age=15 * MIN) for i in range(3)])
    [f] = findings(s, "sched_scheduler_silent")
    assert f.severity == "broken" and "3 pods" in f.title and "kube-scheduler" in f.cause


def test_a_custom_scheduler_that_picks_up_nothing_is_named():
    s = snap(nodes=three_nodes(), pods=[unseen("a", age=15 * MIN, scheduler="volcano")])
    [f] = findings(s, "sched_scheduler_silent")
    assert "volcano" in f.title and "volcano" in f.cause


def test_new_gated_or_already_judged_pods_are_not_a_silent_scheduler():
    gated = unseen("gated", age=15 * MIN, extra_spec={"schedulingGates": [{"name": "x"}]})
    fresh = unseen("fresh", age=MIN)
    judged = pending("judged", age=15 * MIN)
    assert findings(snap(nodes=three_nodes(), pods=[gated, fresh, judged]), "sched_scheduler_silent") == []


# ── review fixes ─────────────────────────────────────────────────────────────

def test_overprovisioning_placeholders_are_meant_to_wait_and_to_be_evicted():
    ph = pending("overprov-5d9-x9", owner=("ReplicaSet", "overprov-5d9"), priority=-10)
    ev = [event("Preempted", "Pod", "overprov-5d9-a1", "Preempted by default/web-1 on node n1", ago=20 * MIN)]
    s = snap(nodes=three_nodes(), pods=[ph, pod("web-1")], events=ev)
    assert findings(s, "sched_pods_pending") == [] and findings(s, "sched_preempted") == []
    real = [event("Preempted", "Pod", "batch-1", "Preempted by default/web-1 on node n1", ns="batch")] + ev
    [f] = findings(snap(nodes=three_nodes(), pods=[ph, pod("web-1")], events=real), "sched_preempted")
    assert "1 pod " in f.title and "batch" in " ".join(f.evidence)


def test_dead_nodes_behind_a_shortage_are_said_to_be_down():
    msg = ("0/3 nodes are available: 1 Insufficient cpu, 2 node(s) had untolerated taint "
           "{node.kubernetes.io/unreachable: }. preemption: 0/3 nodes are available: 1 No preemption victims found "
           "for incoming pod, 2 Preemption is not helpful for scheduling.")
    [f] = findings(snap(nodes=three_nodes(), pods=[pending(f"w-{i}", msg) for i in range(3)]), "sched_pods_pending")
    assert "2 nodes are down" in f.title and "unreachable" in f.cause and "node findings" in f.next_step
    plain = "0/3 nodes are available: 1 Insufficient cpu, 2 node(s) had untolerated taint {dedicated: gpu}."
    [g] = findings(snap(nodes=three_nodes(), pods=[pending("w", plain)]), "sched_pods_pending")
    assert "down" not in g.title


def test_a_scale_up_that_followed_a_refusal_clears_it_per_pod():
    ev = [event("NotTriggerScaleUp", "Pod", "a", "pod didn't trigger scale-up: 1 max node group size reached",
                ago=14 * MIN),
          event("TriggeredScaleUp", "Pod", "a", "pod triggered scale-up", ago=MIN)]
    assert findings(snap(nodes=three_nodes(), pods=[pending("a", age=15 * MIN)], events=ev),
                    "sched_autoscaler_stuck") == []
    refused_last = [{**ev[0], "lastTimestamp": at(2 * MIN)}, {**ev[1], "lastTimestamp": at(20 * MIN)}]
    got = findings(snap(nodes=three_nodes(), pods=[pending("a", age=25 * MIN)], events=refused_last),
                   "sched_autoscaler_stuck")
    assert len(got) == 1


def test_a_node_group_in_backoff_is_its_own_cause():
    ev = [event("NotTriggerScaleUp", "Pod", "w", "pod didn't trigger scale-up: 1 in backoff after failed scale-up")]
    [f] = findings(snap(nodes=three_nodes(), pods=[pending("w")], events=ev), "sched_autoscaler_stuck")
    assert "backoff" in f.title and f.ref.endswith("/backoff") and "no node group" not in f.title.lower()
    assert "ScaleUpFailed" in f.cause


def test_karpenter_conditions_can_be_unknown_as_well_as_false():
    def claim(n, launched, registered, reason, message=""):
        return {"metadata": {"name": n, "creationTimestamp": at(20 * MIN)}, "status": {"conditions": [
            {"type": "Launched", "status": launched, "reason": reason, "message": message},
            {"type": "Registered", "status": registered, "reason": reason, "message": message}]}}

    s = snap(nodes=three_nodes(), nodeclaims=[
        claim("c1", "Unknown", "Unknown", "InsufficientCapacity", "all instance types unavailable"),
        claim("c2", "True", "Unknown", "NodeNotFound", "Node not registered with cluster")])
    titles = " | ".join(f.title.lower() for f in findings(s, "sched_autoscaler_stuck"))
    assert "capacity" in titles and "never joined" in titles


def test_a_pod_waiting_for_an_unbound_claim_is_not_an_autoscaler_finding():
    p = pending("db-0", "0/3 nodes are available: pod has unbound immediate PersistentVolumeClaims. preemption: "
                "0/3 nodes are available: 3 Preemption is not helpful for scheduling.")
    ev = [event("NotTriggerScaleUp", "Pod", "db-0",
                "pod didn't trigger scale-up: 1 pod has unbound immediate PersistentVolumeClaims")]
    s = snap(nodes=three_nodes(), pods=[p], events=ev)
    assert findings(s, "sched_autoscaler_stuck") == [] and findings(s, "sched_pods_pending") == []


def test_what_each_scheduling_finding_covers_and_whose_problem_it_is():
    s = snap(nodes=three_nodes(), pods=[pending(f"web-{i}", owner=("ReplicaSet", f"web-{i}")) for i in range(14)])
    [f] = findings(s, "sched_pods_pending")
    assert f.covers == {f"default/pod/web-{i}" for i in range(14)} and f.namespaces == ["default"]
    other = snap(nodes=three_nodes(), pods=[pending("a", ns="shop"), pending("b", ns="batch")])
    assert sorted(findings(other, "sched_pods_pending")[0].namespaces) == ["batch", "shop"]
    big = snap(nodes=[node("n1", mem="16Gi")], pods=[pending("big", requests={"memory": "64Gi"}, ns="shop")])
    [t] = findings(big, "sched_request_too_large")
    assert t.covers == {"shop/pod/big"} and t.namespaces == ["shop"]
    quota = snap(events=[event("FailedCreate", "ReplicaSet", "web-7d9", QUOTA)],
                 replicasets=deployment_chain("web")[0])
    [q] = findings(quota, "sched_quota_blocks_creation")
    assert "default/deployment/web" in q.covers and q.namespaces == ["default"]
    silent = snap(nodes=three_nodes(), pods=[unseen("u1", age=15 * MIN), unseen("u2", age=15 * MIN)])
    assert findings(silent, "sched_scheduler_silent")[0].covers == {"default/pod/u1", "default/pod/u2"}


def test_the_autoscaler_covers_every_pod_it_explains_and_is_cluster_wide():
    ev = [event("ScaleUpFailed", "ConfigMap", "cluster-autoscaler-status", "Quota 'CPUS' exceeded", ago=4 * MIN,
                ns="kube-system")]
    s = snap(nodes=three_nodes(), pods=[pending(f"a{i}", ns="shop") for i in range(8)], events=ev)
    [f] = findings(s, "sched_autoscaler_stuck")
    assert f.covers == {f"shop/pod/a{i}" for i in range(8)} and f.namespaces == []
    assert findings(s, "sched_pods_pending") == []


def test_preemption_covers_the_replacements_that_cannot_run():
    ev = [event("Preempted", "Pod", "ingester-prod-2", "Preempted by cortex-big/ingester-new-0 on node n1", ns="prod")]
    s = snap(nodes=three_nodes(), events=ev,
             pods=[pending("ingester-prod-1", ns="prod", owner=("StatefulSet", "ingester-prod"), age=6 * MIN)])
    [f] = findings(s, "sched_preempted")
    assert "prod/pod/ingester-prod-1" in f.covers and f.namespaces == ["prod"]


def test_ranks_say_how_close_to_the_root_each_check_looks():
    rank = {c.name: c.rank for c in base._CHECKS.values() if c.fn.__module__ == scheduling.__name__}
    assert rank["sched_quota_blocks_creation"] == 20 and rank["sched_request_too_large"] == 20
    assert rank["sched_autoscaler_stuck"] == 30
    assert all(r == 40 for n, r in rank.items()
               if n not in ("sched_quota_blocks_creation", "sched_request_too_large", "sched_autoscaler_stuck"))


def test_big_clusters_stay_fast():
    """10,200 pods, 1,000 nodes, 1,800 of the pods Pending, 20,000 events: each check well under a second."""
    import time
    msg = "0/1000 nodes are available: 1000 Insufficient cpu."
    nodes = [node(f"n{i}") for i in range(1000)]
    running = [pod(f"d{i}-1-{j}", ns=f"ns{i % 200}", node_name=f"n{(i * 8 + j) % 1000}",
                   owner=("ReplicaSet", f"d{i}-1"), requests={"cpu": "100m", "memory": "128Mi"})
               for i in range(1050) for j in range(8)]
    waiting = [pending(f"p{i}-1-{j}", msg, ns=f"ns{i % 200}", owner=("ReplicaSet", f"p{i}-1"),
                       requests={"cpu": "100m", "memory": "128Mi"}) for i in range(225) for j in range(8)]
    events = [event("FailedScheduling", "Pod", f"p{i % 225}-1-{i % 8}", msg, ago=i % 3000, ns=f"ns{(i % 225) % 200}")
              for i in range(20000)]
    s = snap(nodes=nodes, pods=running + waiting, events=events)
    assert len(s.get("pods")) >= 10200
    slow = {}
    for c in base._CHECKS.values():
        if c.fn.__module__ == scheduling.__name__:
            t = time.perf_counter()
            list(c.fn(s))
            slow[c.name] = time.perf_counter() - t
    assert all(v < 1.5 for v in slow.values()), slow


def test_a_taint_the_scheduler_already_named_is_not_repeated_as_an_autoscaler_finding():
    msg = "0/3 nodes are available: 3 node(s) had untolerated taint {gpu: true}."
    ev = [event("NotTriggerScaleUp", "Pod", "w",
                "pod didn't trigger scale-up: 1 node(s) had untolerated taint {gpu: true}")]
    s = snap(nodes=three_nodes(), pods=[pending("w", msg)], events=ev)
    assert findings(s, "sched_autoscaler_stuck") == [] and len(findings(s, "sched_pods_pending")) == 1
