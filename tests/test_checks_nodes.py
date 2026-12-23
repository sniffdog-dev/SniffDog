"""Node checks (backend/harness/checks/nodes.py): what is wrong with the machines, and why."""

import datetime as dt

import pytest

from backend.harness.checks import base, nodes
from backend.harness.checks.base import Snapshot, ts

NOW = ts("2026-12-18T12:00:00Z")
MIN, HOUR, DAY = 60, 3600, 86400


def at(ago: float) -> str:
    return dt.datetime.fromtimestamp(NOW - ago, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cond(kind, state, reason="", message="", since=2 * HOUR):
    return {"type": kind, "status": state, "reason": reason, "message": message, "lastTransitionTime": at(since),
            "lastHeartbeatTime": at(30)}


def node(name="n1", *, ready="True", reason="KubeletReady", message="kubelet is posting ready status", since=2 * HOUR,
         age=30 * DAY, zone="eu-west-1a", pool="default", kubelet="v1.33.2", os="Bottlerocket OS 1.20",
         flags=None, extra=(), unschedulable=False, managed=None, taints=None, ip=None, **meta):
    flags = flags or {}
    conds = [cond("Ready", ready, reason, message, since)]
    conds += [cond(t, flags.get(t, "False"), message="x") for t in ("MemoryPressure", "DiskPressure", "PIDPressure")]
    conds += list(extra)
    n = {"metadata": {"name": name, "creationTimestamp": at(age), "labels": {
            "topology.kubernetes.io/zone": zone, "eks.amazonaws.com/nodegroup": pool}, **meta},
         "spec": {"unschedulable": unschedulable, **({"taints": taints} if taints else {})},
         "status": {"conditions": conds, "addresses": [{"type": "InternalIP", "address": ip or "10.0.0.1"}],
                    "nodeInfo": {"kubeletVersion": kubelet, "osImage": os, "kernelVersion": "6.1"}}}
    if managed is not None:
        n["metadata"]["managedFields"] = [{"manager": "kubectl-drain", "operation": "Update", "time": at(managed),
                                           "fieldsType": "FieldsV1", "fieldsV1": {"f:spec": {"f:unschedulable": {}}}}]
    return n


def pod(name, node_name="n1", ns="default", phase="Running", owner=None, age=DAY, restarts=0, killed=None,
        requests=None, limits=None, job=None, reason=None, message=None, started=True, ready=True,
        killed_ago=20 * MIN, bound=None, evicted_ago=10 * MIN, exit_code=137):
    res = {k: v for k, v in (("requests", requests), ("limits", limits)) if v}
    c = {"name": "main", "resources": res}
    cs = {"name": "main", "restartCount": restarts, "ready": ready}
    if killed:
        cs["lastState"] = {"terminated": {"reason": killed, "exitCode": exit_code, "finishedAt": at(killed_ago)}}
    refs = []
    if owner:
        refs.append({"kind": owner[0], "name": owner[1], "controller": True})
    if job:
        refs.append({"kind": "Job", "name": job, "controller": True})
    st = {"phase": phase, "containerStatuses": [cs],
          "conditions": [{"type": "Ready", "status": "True" if ready else "False",
                          "lastTransitionTime": at(evicted_ago if reason else age)},
                         {"type": "PodScheduled", "status": "True",
                          "lastTransitionTime": at(age if bound is None else bound)}]}
    if started:
        st["startTime"] = at(age - 5)
    if reason:
        st.update(reason=reason, message=message or "")
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": at(age), "ownerReferences": refs},
            "spec": {"nodeName": node_name, "containers": [c]}, "status": st}


def event(reason, obj, message="", ago=10 * MIN, kind="Node", count=1, ns=""):
    return {"reason": reason, "message": message, "count": count, "lastTimestamp": at(ago),
            "involvedObject": {"kind": kind, "name": obj, "namespace": ns}, "metadata": {"name": f"{obj}.{reason}"}}


def snap(*, node_list=(), pods=(), events=(), leases=None, metrics=None, version="v1.33.2", jobs=()):
    objects = {"nodes": list(node_list), "pods": list(pods), "events": list(events), "jobs": list(jobs)}
    if leases is not None:
        objects["leases"] = leases
    return Snapshot(objects=objects, metrics=metrics or {}, now=NOW, version=version)


def findings(s, which=None):
    out = []
    for c in list(base._CHECKS.values()):  # a check may load another one while it runs
        if c.fn.__module__ == nodes.__name__ and (which is None or c.name == which):
            out += list(c.fn(s))
    return out


def vec(label_key, label, value, **more):
    return {"metric": {label_key: label, **more}, "value": [0, str(value)]}


# ── a healthy cluster says nothing ───────────────────────────────────────────

def test_healthy_cluster_is_silent_even_single_node():
    s = snap(node_list=[node("kind-control-plane", kubelet="v1.33.2", zone="", pool="")],
             pods=[pod("etcd", "kind-control-plane", "kube-system"), pod("web-1", "kind-control-plane")],
             events=[event("NodeReady", "kind-control-plane")],
             leases=[{"metadata": {"name": "kind-control-plane"}, "spec": {"renewTime": at(5)}}],
             metrics={"node_disk_available": [vec("node", "kind-control-plane", 0.6)],
                      "node_inodes_free": [vec("node", "kind-control-plane", 0.9)],
                      "node_memory_available": [vec("node", "kind-control-plane", 0.4)]})
    assert findings(s) == []


def test_every_node_check_survives_nulls_and_empty_snapshots():
    junk = {"metadata": None, "spec": None, "status": None}
    s = Snapshot(objects={"nodes": [junk, {"metadata": {"name": "x"}}, {}], "pods": [junk, {}], "events": [{}, junk],
                          "leases": [junk], "jobs": [junk]},
                 metrics={"node_disk_available": [{"metric": None, "value": None}]}, now=NOW, version="")
    assert findings(s) == []
    assert findings(Snapshot(now=NOW)) == []


def test_checks_are_registered_in_the_nodes_area():
    mine = [c for c in base._CHECKS.values() if c.fn.__module__ == nodes.__name__]
    assert mine and {c.area for c in mine} == {"nodes"}
    assert all(c.name.startswith("node_") for c in mine)


# ── node_not_ready ───────────────────────────────────────────────────────────

def test_a_node_the_kubelet_stopped_reporting_for_is_broken_with_its_own_words():
    s = snap(node_list=[node("n1"), node("n2", ready="Unknown", reason="NodeStatusUnknown",
                                         message="Kubelet stopped posting node status.", since=12 * MIN)],
             pods=[pod("a", "n2"), pod("b", "n2"), pod("c", "n1")])
    [f] = findings(s, "node_not_ready")
    assert f.severity == "broken" and f.area == "nodes" and f.ref == "node/n2" and f.affects == 2
    assert "n2" in f.title and "not ready" in f.title.lower()
    assert any("Kubelet stopped posting node status." in e for e in f.evidence)
    assert f.since == pytest.approx(NOW - 12 * MIN, abs=1) and f.command.startswith("kubectl describe node n2")


def test_the_kubelets_reason_explains_a_node_that_says_it_is_not_ready():
    s = snap(node_list=[node("n1", ready="False", reason="KubeletNotReady",
                             message="container runtime is down,PLEG is not healthy: pleg was last seen active "
                             "3m21s ago")])
    [f] = findings(s, "node_not_ready")
    assert "runtime" in f.cause.lower() and "PLEG is not healthy" in " ".join(f.evidence)
    cni = snap(node_list=[node("n1", ready="False", reason="KubeletNotReady", message="container runtime network not "
               "ready: NetworkReady=false reason:NetworkPluginNotReady message:Network plugin returns error: cni "
               "plugin "
               "not initialized")])
    assert "network plugin" in findings(cni, "node_not_ready")[0].cause.lower()


@pytest.mark.parametrize("kw", [
    {"age": 2 * MIN, "ready": "False", "reason": "KubeletNotReady", "message": "container runtime network not ready"},
    {"ready": "Unknown", "since": 20},
    {"ready": "Unknown", "deletionTimestamp": "2026-12-18T11:59:00Z"},
])
def test_new_flapping_or_deleted_nodes_are_not_reported(kw):
    assert findings(snap(node_list=[node("n1", **kw)]), "node_not_ready") == []


def test_a_node_without_a_ready_condition_is_unknown_not_failing():
    n = {"metadata": {"name": "n1", "creationTimestamp": at(DAY)}, "status": {"conditions": []}}
    assert findings(snap(node_list=[n]), "node_not_ready") == []


def test_several_nodes_down_together_are_one_finding_grouped_by_what_they_share():
    down = dict(ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.",
                since=9 * MIN, zone="eu-west-1b", pool="workers")
    s = snap(node_list=[node(f"w{i}", **down) for i in range(1, 4)]
             + [node("w4", zone="eu-west-1a", pool="workers"), node("w5", zone="eu-west-1c", pool="workers"),
                node("c1", zone="eu-west-1a", pool="control")])
    [f] = findings(s, "node_not_ready")
    assert f.ref.startswith("nodes/") and "3 of 6" in f.title
    assert "zone eu-west-1b" in f.cause
    assert "node pool" not in f.cause  # the healthy workers share it, so it explains nothing


def test_nodes_failing_together_on_one_os_image_point_at_the_update():
    bad = dict(ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.",
               since=14 * MIN, os="Ubuntu 22.04.2 LTS")
    s = snap(node_list=[node(f"u{i}", zone=z, pool="a", **bad) for i, z in enumerate(("a", "b", "c"))]
             + [node("b1", pool="b", os="Bottlerocket OS 1.20"),
                node("b2", pool="b", zone="b", os="Bottlerocket OS 1.20")])
    [f] = findings(s, "node_not_ready")
    assert "OS image Ubuntu 22.04.2 LTS" in f.cause and "same time" in f.cause


def test_every_node_down_is_said_plainly():
    bad = dict(ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.",
               since=9 * MIN)
    [f] = findings(snap(node_list=[node("a", **bad), node("b", **bad)]), "node_not_ready")
    assert "every node" in f.title.lower() or "all 2" in f.title.lower()


def test_a_dead_node_folds_in_pressure_and_a_memory_culprit():
    s = snap(node_list=[node("n1", ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node "
                             "status.", since=8 * MIN, flags={"MemoryPressure": "True"})],
             events=[event("SystemOOM", "n1", "System OOM encountered, victim process: java, pid: 99")],
             pods=[pod("batch-1", "n1", owner=("DaemonSet", "agent"), killed="OOMKilled", restarts=2)])
    [f] = findings(s, "node_not_ready")
    assert "MemoryPressure" in f.cause and "SystemOOM" in " ".join(f.evidence)
    assert findings(s, "node_out_of_memory") == []  # one root cause, one finding


# ── outages: Saltside, Datadog ───────────────────────────────────────────────

def test_outage_saltside():
    """Three small t2 workers with 90% full 20GB disks: runtime and kubelet die while charts install."""
    down = dict(ready="False", reason="KubeletNotReady", since=25 * MIN,
                message="container runtime is down,PLEG is not healthy: pleg was last seen active 6m ago")
    ns = [node(f"ip-10-1-0-{i}", ip=f"10.1.0.{i}", zone="us-east-1a", pool="nodes", **down) for i in (11, 12, 13)]
    pods = [pod("tiller-deploy-1", "ip-10-1-0-11", "kube-system", phase="Running", restarts=9, killed="Error"),
            pod("api-1", "ip-10-1-0-12", phase="Unknown", ready=False), pod("api-2", "ip-10-1-0-13", phase="Unknown",
                                                                           ready=False)]
    s = snap(node_list=ns, pods=pods, metrics={"node_disk_available": [vec("node", "ip-10-1-0-11", 0.10),
                                                                       vec("node", "ip-10-1-0-12", 0.09)]})
    got = findings(s)
    down_f = next(f for f in got if f.check == "node_not_ready")
    assert down_f.severity == "broken" and "3" in down_f.title and "every node" in down_f.title.lower()
    assert "container runtime" in down_f.cause.lower()
    # the disk was 90% full: the API can show that only with metrics, and it is folded into the dead nodes' finding;
    # it cannot show the EBS IOPS limit behind it
    assert "disk is nearly full" in down_f.cause.lower() and not any(f.check == "node_disk_full" for f in got)
    assert not any("iops" in (f.cause + f.title).lower() for f in got)


def test_outage_datadog():
    """A systemd update deleted the CNI routes on running Ubuntu nodes: tens of thousands went offline at once.
    The API shows only the symptom: many nodes Unknown at once, sharing an OS image. It cannot show systemd or
    routes."""
    bad = dict(ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.",
               since=30 * MIN, os="Ubuntu 22.04.2 LTS", kubelet="v1.25.6")
    fleet = [node(f"u{i}", pool=f"p{i % 2}", zone="a", **bad) for i in range(6)]
    fleet += [node(f"ok{i}", os="Flatcar Container Linux 3510", kubelet="v1.25.6", zone="a") for i in range(2)]
    got = findings(snap(node_list=fleet, version="v1.25.6"))
    [f] = [f for f in got if f.check == "node_not_ready"]
    assert f.severity == "broken" and "6 of 8" in f.title and "OS image Ubuntu 22.04.2 LTS" in f.cause
    assert "systemd" not in f.cause.lower() and "route" not in f.cause.lower()


# ── node_out_of_memory ───────────────────────────────────────────────────────

def test_system_oom_names_the_daemonset_in_another_namespace():
    """Blue Matador: SystemOOM on a node, nothing in the app namespace restarted; fluentd in `logging` had no limit."""
    s = snap(node_list=[node("ip-10-0-3-11"), node("ip-10-0-3-12")],
             events=[event("SystemOOM", "ip-10-0-3-11", "System OOM encountered, victim process: ruby, pid: 31254",
                           ago=40 * MIN)],
             pods=[pod("web-1", "ip-10-0-3-11", requests={"memory": "512Mi"}, limits={"memory": "1Gi"}),
                   pod("fluentd-sumologic-x2k", "ip-10-0-3-11", "logging", owner=("DaemonSet", "fluentd-sumologic"),
                       restarts=1, killed="OOMKilled", requests={"memory": ""}),
                   pod("fluentd-sumologic-q9z", "ip-10-0-3-12", "logging", owner=("DaemonSet", "fluentd-sumologic"))])
    [f] = findings(s, "node_out_of_memory")
    assert f.severity == "at_risk" and f.ref == "node/ip-10-0-3-11"
    assert "logging/fluentd-sumologic-x2k" in " ".join(f.evidence) + f.cause
    assert "DaemonSet" in f.cause and "no memory limit" in f.cause
    assert "ruby" in " ".join(f.evidence) and "namespace" in f.next_step.lower()


def test_outage_blue_matador():
    """The API keeps SystemOOM for an hour, the restarted DaemonSet pods and their missing limit. It has no record of
    the Ruby GC cause or the EBS burst balance, so the finding must not claim either."""
    s = snap(node_list=[node("n1")],
             events=[event("SystemOOM", "n1", "System OOM encountered, victim process: ruby, pid: 8", ago=50 * MIN)],
             pods=[pod("fluentd-sumologic-aa", "n1", "sumologic", owner=("DaemonSet", "fluentd-sumologic"), restarts=1,
                       killed="OOMKilled")])
    [f] = findings(s, "node_out_of_memory")
    text = (f.title + f.cause + " ".join(f.evidence)).lower()
    assert "sumologic/fluentd-sumologic-aa" in text and "burst" not in text and "gc" not in text


def test_the_biggest_consumer_is_named_when_metrics_exist():
    s = snap(node_list=[node("n1", flags={"MemoryPressure": "True"})],
             events=[event("SystemOOM", "n1", "System OOM encountered, victim process: x, pid: 1")],
             pods=[pod("small", "n1", requests={"memory": "256Mi"}), pod("hog-7f", "n1", "ops",
                                                                         owner=("DaemonSet", "hog"),
                                                                         requests={"memory": "128Mi"})],
             metrics={"pod_memory_working_set": [vec("pod", "small", 200 * 2**20, namespace="default"),
                                                 vec("pod", "hog-7f", 3 * 2**30, namespace="ops")]})
    [f] = findings(s, "node_out_of_memory")
    assert f.severity == "broken" and f.evidence[0].startswith("ops/hog-7f") and "128Mi" in f.evidence[0]
    assert "biggest" in f.cause.lower()


def test_an_eviction_message_names_who_was_using_the_memory():
    msg = ("The node was low on resource: memory. Threshold quantity: 100Mi, available: 80Mi. Container loader was "
           "using 6Gi, request is 100Mi, has larger consumption of memory.")
    s = snap(node_list=[node("n1", flags={"MemoryPressure": "True"})],
             pods=[pod("loader-1", "n1", "etl", phase="Failed", reason="Evicted", message=msg)])
    [f] = findings(s, "node_out_of_memory")
    assert "etl/loader-1" in f.cause and "etl/loader-1" in f.next_step and "6Gi" in " ".join(f.evidence)
    assert "memory pressure" in f.title and "reports memory pressure" not in f.cause  # said once


def test_container_limit_kills_and_old_events_are_not_a_node_out_of_memory():
    s = snap(node_list=[node("n1")], events=[
        event("OOMKilling", "n1", "Memory cgroup out of memory: Killed process 123 (java) total-vm:1kB"),
        event("SystemOOM", "n1", "System OOM encountered", ago=3 * HOUR)])
    assert findings(s, "node_out_of_memory") == []


def test_low_available_memory_is_at_risk_and_a_missing_metric_is_unknown():
    s = snap(node_list=[node("n1"), node("n2")], metrics={"node_memory_available": [vec("node", "n1", 0.03),
                                                                                   vec("node", "n2", 0.5)]})
    [f] = findings(s, "node_out_of_memory")
    assert f.severity == "at_risk" and f.ref == "node/n1"
    assert findings(snap(node_list=[node("n1")]), "node_out_of_memory") == []


# ── node_disk_full ───────────────────────────────────────────────────────────

def test_disk_pressure_is_broken_and_names_what_the_kubelet_blamed():
    msg = ("The node was low on resource: ephemeral-storage. Threshold quantity: 10%, available: 3%. Container app was "
           "using 40Gi, request is 0, has larger consumption of ephemeral-storage.")
    s = snap(node_list=[node("n1", flags={"DiskPressure": "True"}), node("n2")],
             pods=[pod("api-6d", "n1", phase="Failed", reason="Evicted", message=msg)])
    [f] = findings(s, "node_disk_full")
    assert f.severity == "broken" and f.ref == "node/n1" and "40Gi" in " ".join(f.evidence)


def test_image_garbage_collection_failing_is_at_risk():
    s = snap(node_list=[node("n1")], events=[event("ImageGCFailed", "n1", "failed to garbage collect required amount "
                                                   "of images. Wanted to free 8590512537 bytes, but freed 0 bytes")])
    [f] = findings(s, "node_disk_full")
    assert f.severity == "at_risk" and "freed 0 bytes" in " ".join(f.evidence)


@pytest.mark.parametrize("free,want", [(0.5, None), (0.2, None), (0.09, "at_risk"), (0.04, "at_risk")])
def test_disk_and_inode_metrics_alone_say_almost_never_broken(free, want):
    for metric in ("node_disk_available", "node_inodes_free"):
        got = findings(snap(node_list=[node("n1")], metrics={metric: [vec("node", "n1", free)]}), "node_disk_full")
        assert [f.severity for f in got] == ([want] if want else [])


def test_metrics_are_matched_to_a_node_by_its_ip_when_the_label_is_missing():
    s = snap(node_list=[node("ip-10-0-9-9", ip="10.0.9.9")],
             metrics={"node_disk_available": [vec("instance", "10.0.9.9:9100", 0.04)]})
    [f] = findings(s, "node_disk_full")
    assert f.ref == "node/ip-10-0-9-9"


# ── pid pressure, host problems ──────────────────────────────────────────────

def test_pid_pressure():
    s = snap(node_list=[node("n1", flags={"PIDPressure": "True"}), node("n2")])
    [f] = findings(s, "node_pid_pressure")
    assert f.severity == "broken" and f.ref == "node/n1" and "process" in f.cause.lower()


def test_node_problem_detector_conditions():
    deadlock = cond("KernelDeadlock", "True", "DockerHung", "task docker:1234 blocked for more than 120 seconds")
    ro = cond("ReadonlyFilesystem", "True", "FilesystemIsReadOnly", "Remounting filesystem read-only")
    frequent = cond("FrequentKubeletRestart", "True", "FrequentKubeletRestart", "kubelet restarted 6 times")
    fine = cond("KernelDeadlock", "False", "KernelHasNoDeadlock", "kernel has no deadlock")
    s = snap(node_list=[node("a", extra=[deadlock]), node("b", extra=[ro]), node("c", extra=[frequent]),
                        node("d", extra=[fine])])
    got = {f.ref: f for f in findings(s, "node_host_problem")}
    assert set(got) == {"node/a", "node/b", "node/c"}
    assert got["node/a"].severity == "broken" and "blocked for more than 120" in " ".join(got["node/a"].evidence)
    assert got["node/b"].severity == "broken" and got["node/c"].severity == "at_risk"


def test_aws_style_health_conditions_are_inverted():
    s = snap(node_list=[node("a", extra=[cond("ContainerRuntimeReady", "False", "Down", "containerd is not running")]),
                        node("b", extra=[cond("ContainerRuntimeReady", "True", "Ok", "fine")])])
    [f] = findings(s, "node_host_problem")
    assert f.ref == "node/a" and "runtime" in f.title.lower()


def test_nodes_with_the_same_host_problem_are_one_finding():
    ro = cond("ReadonlyFilesystem", "True", "FilesystemIsReadOnly", "Remounting filesystem read-only")
    [f] = findings(snap(node_list=[node("a", extra=[ro]), node("b", extra=[ro]), node("c")]), "node_host_problem")
    assert f.ref.startswith("nodes/") and "2" in f.title


def test_a_node_without_a_pod_network_is_reported_unless_it_is_new():
    net = cond("NetworkUnavailable", "True", "NoRouteCreated", "Node created without a route", since=HOUR)
    assert findings(snap(node_list=[node("a", extra=[net])]), "node_host_problem")[0].severity == "broken"
    new = cond("NetworkUnavailable", "True", "NoRouteCreated", "Node created without a route", since=60)
    assert findings(snap(node_list=[node("a", extra=[new], age=90)]), "node_host_problem") == []


# ── reboots ──────────────────────────────────────────────────────────────────

def test_a_node_that_keeps_rebooting_is_at_risk_a_single_reboot_is_not():
    s = snap(node_list=[node("n1"), node("n2")], events=[
        event("Rebooted", "n1", "Node n1 has been rebooted, boot id: aaa", ago=50 * MIN),
        event("Rebooted", "n1", "Node n1 has been rebooted, boot id: bbb", ago=12 * MIN),
        event("Rebooted", "n2", "Node n2 has been rebooted, boot id: ccc", ago=12 * MIN)])
    [f] = findings(s, "node_reboots")
    assert f.severity == "at_risk" and f.ref == "node/n1" and "2" in f.title


def test_outage_moonlight_kernel_panics_are_seen_as_reboots_not_as_a_cause():
    """Moonlight: 100% CPU, kernel panic, node gone, pods moved on and did it again. The API shows reboots (and
    NotReady while it lasts) and all replicas on one node (a scheduling check); it cannot show the panic or the CPU."""
    s = snap(node_list=[node("gke-1"), node("gke-2")], events=[
        event("Rebooted", "gke-1", "Node gke-1 has been rebooted, boot id: a", ago=55 * MIN),
        event("Rebooted", "gke-1", "Node gke-1 has been rebooted, boot id: b", ago=20 * MIN),
        event("NodeNotReady", "gke-1", "Node gke-1 status is now: NodeNotReady", ago=21 * MIN)])
    [f] = findings(s, "node_reboots")
    assert "likely" in f.cause.lower() and ("kernel" in f.cause.lower() or "hardware" in f.cause.lower())
    assert "cpu" not in (f.title + f.cause).lower()  # nothing in the API says the CPU was at 100%


# ── cordoned ─────────────────────────────────────────────────────────────────

def test_a_node_cordoned_for_days_is_a_notice_with_the_time():
    s = snap(node_list=[node("n1", unschedulable=True, managed=3 * DAY), node("n2")])
    [f] = findings(s, "node_cordoned_long")
    assert f.severity == "notice" and f.ref == "node/n1" and "3 days" in f.title


def test_every_node_cordoned_is_at_risk():
    s = snap(node_list=[node("n1", unschedulable=True, managed=2 * DAY),
                        node("n2", unschedulable=True, managed=2 * DAY)])
    [f] = findings(s, "node_cordoned_long")
    assert f.severity == "at_risk"


def test_cordons_that_are_new_unknown_or_part_of_a_replacement_are_fine():
    quiet = [node("fresh", unschedulable=True, managed=2 * HOUR), node("unknown", unschedulable=True),
             node("scaling-down", unschedulable=True, managed=3 * DAY,
                  taints=[{"key": "ToBeDeletedByClusterAutoscaler", "effect": "NoSchedule"}]),
             node("karpenter", unschedulable=True, managed=3 * DAY,
                  taints=[{"key": "karpenter.sh/disrupted", "effect": "NoSchedule"}]),
             node("dying", unschedulable=True, managed=3 * DAY, deletionTimestamp=at(60)),
             node("ok", unschedulable=False)]
    assert findings(snap(node_list=quiet), "node_cordoned_long") == []


# ── version skew ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("kubelet,bad", [("v1.33.2", False), ("v1.30.9-eks-abc", False), ("v1.29.1", True),
                                         ("v1.34.0", True), ("v1.33.2+k3s1", False), ("garbage", False)])
def test_kubelet_skew_against_the_api_server(kubelet, bad):
    got = findings(snap(node_list=[node("n1", kubelet=kubelet)]), "node_version_skew")
    assert bool(got) is bad
    if bad:
        assert got[0].severity == "at_risk" and kubelet in " ".join(got[0].evidence)


def test_old_kubelets_are_held_to_the_old_rule_and_an_unknown_server_version_is_unknown():
    assert findings(snap(node_list=[node("n1", kubelet="v1.23.0")], version="v1.26.0"), "node_version_skew")
    assert not findings(snap(node_list=[node("n1", kubelet="v1.25.0")], version="v1.28.0"), "node_version_skew")
    assert not findings(snap(node_list=[node("n1", kubelet="v1.20.0")], version=""), "node_version_skew")


def test_skewed_nodes_are_one_finding():
    s = snap(node_list=[node(f"n{i}", kubelet="v1.28.3") for i in range(4)] + [node("ok")])
    [f] = findings(s, "node_version_skew")
    assert "4 nodes" in f.title and f.ref.startswith("nodes/")


# ── stale leases ─────────────────────────────────────────────────────────────

def lease(n, ago):
    return {"metadata": {"name": n, "namespace": "kube-node-lease"},
            "spec": {"holderIdentity": n, "renewTime": at(ago)}}


def test_a_stale_lease_on_a_node_that_still_says_ready_is_at_risk():
    s = snap(node_list=[node("n1"), node("n2")], leases=[lease("n1", 9 * MIN), lease("n2", 8)])
    [f] = findings(s, "node_stale_lease")
    assert f.severity == "at_risk" and f.ref == "node/n1" and "9 minutes" in " ".join(f.evidence + [f.title])


def test_stale_leases_everywhere_point_at_the_controller_manager():
    s = snap(node_list=[node("n1"), node("n2")], leases=[lease("n1", 20 * MIN), lease("n2", 21 * MIN)])
    [f] = findings(s, "node_stale_lease")
    assert "controller" in f.cause.lower()


def test_leases_that_are_fresh_missing_or_on_nodes_already_down_are_silent():
    down = node("n3", ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.")
    s = snap(node_list=[node("n1"), node("n2"), down], leases=[lease("n1", 20), lease("n3", 30 * MIN)])
    assert findings(s, "node_stale_lease") == []
    assert findings(snap(node_list=[node("n1")]), "node_stale_lease") == []  # leases not read: unknown


# ── a Job on dead nodes: named only when it left evidence ────────────────────

EVICT_MEM = ("The node was low on resource: memory. Threshold quantity: 100Mi, available: 80Mi. Container loader was "
             "using 6Gi, request is 100Mi, has larger consumption of memory.")
LOST = dict(ready="Unknown", reason="NodeStatusUnknown", message="Kubelet stopped posting node status.", since=6 * MIN)


def test_outage_universe_a_runaway_job_walks_through_the_nodes():
    """Universe: a reindex Job ate every node's memory, the node died, the Job controller made a pod on the next one.
    The nodes stay the finding. The Job is named as a likely cause only because its pods were OOM-killed or evicted on
    two of the failing nodes; once the nodes heal the API shows nothing, and the Job manifest mistake never shows."""
    dead = dict(LOST, flags={"MemoryPressure": "True"})
    s = snap(node_list=[node("n1", **dead), node("n2", **dead), node("n3", **dead)],
             pods=[pod("reindex-8x4", "n1", job="reindex", ready=False, killed="OOMKilled"),
                   pod("reindex-b7q", "n2", job="reindex", phase="Failed", reason="Evicted", message=EVICT_MEM),
                   pod("reindex-k2p", "n3", job="reindex", ready=False)],
             jobs=[{"metadata": {"name": "reindex", "namespace": "default"}, "status": {"active": 1, "failed": 2}}])
    got = findings(s)
    assert not any(g.check == "node_job_killing_nodes" for g in got)
    [f] = [g for g in got if g.check == "node_not_ready"]
    assert f.severity == "broken" and "likely caused by Job default/reindex" in f.cause
    assert "suspend" not in f.next_step.lower() and "restartpolicy" not in f.cause.lower()


def test_a_zone_outage_is_not_blamed_on_a_healthy_job_running_there():
    zone = [node(f"a{i}", zone="a", **dict(LOST, since=10 * MIN)) for i in range(6)]
    zone += [node(f"b{i}", zone="b") for i in range(6)]
    pods = [pod(f"etl-{i}", f"a{i}", job="etl", ready=False) for i in range(6)]
    pods += [pod(f"etl-b{i}", f"b{i}", job="etl") for i in range(6)]
    jobs = [{"metadata": {"name": "etl", "namespace": "default"}, "status": {"active": 12}}]
    got = findings(snap(node_list=zone, pods=pods, jobs=jobs))
    [f] = [g for g in got if g.check == "node_not_ready"]
    assert "6 of 12" in f.title and "zone a" in f.cause
    assert "job" not in (f.cause + f.next_step + " ".join(f.evidence)).lower()


def test_a_job_with_oom_kills_on_only_one_failing_node_is_not_named():
    s = snap(node_list=[node("n1", **LOST), node("n2", **LOST), node("n3")],
             pods=[pod("j-1", "n1", job="j", killed="OOMKilled"), pod("j-2", "n2", job="j"), pod("j-3", "n3", job="j")])
    [f] = findings(s, "node_not_ready")
    assert "Job" not in f.cause


def test_old_oom_kills_do_not_name_a_job():
    s = snap(node_list=[node("n1", **LOST), node("n2", **LOST)],
             pods=[pod("j-1", "n1", job="j", killed="OOMKilled", killed_ago=20 * DAY),
                   pod("j-2", "n2", job="j", killed="OOMKilled", killed_ago=20 * DAY)])
    assert "Job" not in findings(s, "node_not_ready")[0].cause


def test_node_job_killing_nodes_is_gone():
    assert "node_job_killing_nodes" not in base._CHECKS


# ── a kubelet that does not act on its pods ──────────────────────────────────

def test_outage_zalando_a_kubelet_that_falls_behind_shows_as_pods_it_never_acknowledged():
    """Zalando: one node was left for the builders, the kubelet's 5 QPS API limit made it minutes late reporting pod
    state. The API shows that symptom only (bound pods with no startTime for minutes, on a Ready node); the QPS
    limit lives in the kubelet's flags and logs, so the finding says 'likely behind' and never names it."""
    s = snap(node_list=[node("only"), node("old")],
             pods=[pod(f"build-{i}", "only", age=7 * MIN, started=False, phase="Pending") for i in range(4)]
             + [pod("calm", "old")])
    [f] = findings(s, "node_kubelet_not_acting")
    assert f.ref == "node/only" and f.severity == "broken" and "4 pods" in f.title
    assert "qps" not in (f.cause + f.next_step).lower() and "likely" in f.cause.lower()


def test_pods_that_are_new_or_on_a_node_already_down_do_not_blame_the_kubelet():
    s = snap(node_list=[node("n1"), node("n2", ready="Unknown", reason="NodeStatusUnknown", message="x")],
             pods=[pod(f"a{i}", "n1", age=2 * MIN, started=False, phase="Pending") for i in range(4)]
             + [pod(f"b{i}", "n2", age=9 * MIN, started=False, phase="Pending") for i in range(4)]
             + [pod("lone", "n1", age=9 * MIN, started=False, phase="Pending")])
    assert findings(s, "node_kubelet_not_acting") == []


# ── review fixes ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("taint", ["ToBeDeletedByClusterAutoscaler", "karpenter.sh/disrupted",
                                   "karpenter.sh/unregistered", "karpenter.sh/rebooting"])
def test_a_node_being_removed_on_purpose_gets_fifteen_minutes(taint):
    gone = [{"key": taint, "effect": "NoSchedule"}]
    assert findings(snap(node_list=[node("n1", **dict(LOST, since=3 * MIN), taints=gone)]), "node_not_ready") == []
    assert findings(snap(node_list=[node("n1", **dict(LOST, since=14 * MIN), taints=gone)]), "node_not_ready") == []
    stuck = findings(snap(node_list=[node("n1", **dict(LOST, since=40 * MIN), taints=gone)]), "node_not_ready")
    assert [f.severity for f in stuck] == ["broken"]  # a removal that never finished is a real problem


def test_a_node_the_cloud_shut_down_is_a_notice_not_a_broken_node():
    off = [{"key": "node.cloudprovider.kubernetes.io/shutdown", "effect": "NoSchedule"}]
    s = snap(node_list=[node("aks-1", **dict(LOST, since=DAY), taints=off), node("aks-2")],
             pods=[pod("a", "aks-1", phase="Unknown", ready=False)])
    [f] = findings(s, "node_not_ready")
    assert f.severity == "notice" and "stopped" in f.title.lower() and f.ref == "node/aks-1"
    mixed = snap(node_list=[node("aks-1", **dict(LOST, since=DAY), taints=off), node("dead", **LOST)])
    assert sorted(f.severity for f in findings(mixed, "node_not_ready")) == ["broken", "notice"]


def test_a_memory_gauge_alone_is_almost_out_not_ran_out():
    s = snap(node_list=[node("n1")], metrics={"node_memory_available": [vec("node", "n1", 0.03)]})
    [f] = findings(s, "node_out_of_memory")
    text = f.title + f.cause
    assert "almost out of memory" in f.title and "killed" not in text and "ran out" not in text
    ev = snap(node_list=[node("n1")],
              events=[event("SystemOOM", "n1", "System OOM encountered, victim process: a, pid: 1")])
    assert "ran out of memory" in findings(ev, "node_out_of_memory")[0].title


def test_only_a_recent_oomkilled_container_is_accused_and_counted_once():
    liveness = pod("java-1", "n1", restarts=40, killed="Error", exit_code=137)  # SIGKILL by liveness, not memory
    liveness_old = pod("java-2", "n1", restarts=40, killed="OOMKilled", killed_ago=20 * DAY)
    culprit = pod("agent-x", "n1", restarts=9, killed="OOMKilled", killed_ago=10 * MIN, owner=("DaemonSet", "agent"))
    s = snap(node_list=[node("n1")], pods=[liveness, liveness_old, culprit],
             events=[event("SystemOOM", "n1", "System OOM encountered, victim process: x, pid: 1")])
    [f] = findings(s, "node_out_of_memory")
    text = f.cause + " ".join(f.evidence)
    assert "agent-x" in text and "java-1" not in text and "java-2" not in text
    assert "killed by the kernel 1 time" in text and "9 times" not in text


def test_old_evicted_leftovers_do_not_name_a_consumer():
    old = pod("loader-1", "n1", "etl", phase="Failed", reason="Evicted", message=EVICT_MEM, evicted_ago=20 * DAY)
    s = snap(node_list=[node("n1", flags={"MemoryPressure": "True"})], pods=[old])
    [f] = findings(s, "node_out_of_memory")
    assert "etl/loader-1" not in f.cause + " ".join(f.evidence)


def test_a_disk_gauge_without_disk_pressure_is_never_broken_and_an_exact_zero_is_ignored():
    for free in (0.04, 0.09):
        [f] = findings(snap(node_list=[node("n1")], metrics={"node_disk_available": [vec("node", "n1", free)]}),
                       "node_disk_full")
        assert f.severity == "at_risk"
    zero = snap(node_list=[node("n1")], metrics={"node_disk_available": [vec("node", "n1", 0)]})
    assert findings(zero, "node_disk_full") == []  # a read-only image root is always 100% used
    both = snap(node_list=[node("n1", flags={"DiskPressure": "True"})],
                metrics={"node_disk_available": [vec("node", "n1", 0)]})
    assert findings(both, "node_disk_full")[0].severity == "broken"


def test_node_problem_detector_names_that_upstream_writes():
    conds = [cond("KubeletUnhealthy", "True", "KubeletUnhealthy", "kubelet is not responding"),
             cond("ContainerRuntimeUnhealthy", "True", "ContainerdUnhealthy", "containerd failed the health check"),
             cond("XfsShutdown", "True", "XfsHasShutdown", "XFS filesystem shut down"),
             cond("CperHardwareErrorFatal", "True", "CperHardwareErrorFatal", "fatal hardware error"),
             cond("FrequentUnregisterNetDevice", "True", "UnregisterNetDevice", "net device unregistered often")]
    got = {f.ref: f for f in findings(snap(node_list=[node(f"n{i}", extra=[c]) for i, c in enumerate(conds)]),
                                      "node_host_problem")}
    assert len(got) == 5 and got["node/n1"].title.lower().count("runtime") and got["node/n0"].severity == "broken"
    assert got["node/n4"].severity == "at_risk"
    healthy = [cond("KubeletUnhealthy", "False", "KubeletIsHealthy", "ok"),
               cond("ContainerRuntimeUnhealthy", "False", "ContainerRuntimeIsHealthy", "ok")]
    assert findings(snap(node_list=[node("n1", extra=healthy)]), "node_host_problem") == []


def test_checks_that_read_only_events_need_them():
    assert "events" in base._CHECKS["node_reboots"].needs


def test_pods_bound_a_second_ago_after_waiting_are_not_the_kubelets_fault():
    s = snap(node_list=[node("n1")],
             pods=[pod(f"b-{i}", "n1", age=10 * MIN, bound=1, started=False, phase="Pending") for i in range(3)])
    assert findings(s, "node_kubelet_not_acting") == []
    late = snap(node_list=[node("n1")],
                pods=[pod(f"b-{i}", "n1", age=10 * MIN, bound=7 * MIN, started=False, phase="Pending")
                      for i in range(3)])
    assert len(findings(late, "node_kubelet_not_acting")) == 1
    unknown = pod("c", "n1", age=10 * MIN, started=False, phase="Pending")
    unknown["status"]["conditions"] = []
    assert findings(snap(node_list=[node("n1")], pods=[unknown, unknown]), "node_kubelet_not_acting") == []


def test_dead_nodes_cover_every_pod_on_them_and_node_findings_are_cluster_wide_rank_ten():
    s = snap(node_list=[node("n1", **LOST), node("n2")],
             pods=[pod("a", "n1", phase="Unknown", ready=False), pod("b", "n1", "shop"),
                   pod("c", "n1", "shop", phase="Succeeded"), pod("d", "n2")])
    [f] = findings(s, "node_not_ready")
    assert f.covers == {"default/pod/a", "shop/pod/b"} and f.namespaces == []
    assert all(c.rank == 10 for c in base._CHECKS.values() if c.fn.__module__ == nodes.__name__)


def test_other_node_findings_cover_the_pods_they_name():
    ro = cond("ReadonlyFilesystem", "True", "FilesystemIsReadOnly", "Remounting filesystem read-only")
    s = snap(node_list=[node("n1", extra=[ro]), node("n2")], pods=[pod("a", "n1"), pod("b", "n2")])
    [f] = findings(s, "node_host_problem")
    assert f.covers == {"default/pod/a"}
    oom = snap(node_list=[node("n1")], events=[event("SystemOOM", "n1", "System OOM encountered, victim process: x")],
               pods=[pod("agent-x", "n1", killed="OOMKilled", owner=("DaemonSet", "agent")), pod("web", "n1")])
    assert findings(oom, "node_out_of_memory")[0].covers == {"default/pod/agent-x"}
    stale = snap(node_list=[node("n1")], leases=[lease("n1", 9 * MIN)], pods=[pod("a", "n1")])
    assert findings(stale, "node_stale_lease")[0].covers == {"default/pod/a"}
    stuck = snap(node_list=[node("n1")], pods=[pod(f"b-{i}", "n1", age=10 * MIN, started=False, phase="Pending")
                                                for i in range(2)])
    assert findings(stuck, "node_kubelet_not_acting")[0].covers == {"default/pod/b-0", "default/pod/b-1"}


def test_the_evicted_container_is_said_to_have_no_limit_only_when_it_has_none():
    msg = ("The node was low on resource: memory. Threshold quantity: 100Mi, available: 80Mi. Container main was using 3Gi, "
           "request is 1Gi, has larger consumption of memory.")
    web = pod("web-1", phase="Failed", reason="Evicted", message=msg, limits={"memory": "4Gi"})
    web["spec"]["containers"].append({"name": "sidecar", "resources": {}})
    [f] = findings(snap(node_list=[node("n1", flags={"MemoryPressure": "True"})], pods=[web]), "node_out_of_memory")
    assert "3.0Gi" in f.cause and "no memory limit" not in f.cause

