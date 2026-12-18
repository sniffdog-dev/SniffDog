"""Cluster DNS checks (backend/harness/checks/dns.py): CoreDNS and kube-dns, NodeLocal DNS, and DNS error metrics."""

import datetime as dt

from backend.harness.checks import base, dns
from backend.harness.checks.base import Snapshot

NOW = base.ts("2026-12-18T12:00:00Z")


def iso(ago: float = 0) -> str:
    return dt.datetime.fromtimestamp(NOW - ago, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mine(snap: Snapshot) -> list:
    """Every check in dns.py over one snapshot, the way the runner does it (without importing other areas)."""
    out = []
    for c in base._CHECKS.values():
        if c.fn.__module__ == dns.__name__ and not [n for n in c.needs if n not in snap.objects]:
            out += list(c.fn(snap))
    return out


def by(findings, check):
    return [f for f in findings if f.check == check]


def container(ready=True, restarts=0, last=None, waiting=None, name="coredns"):
    return {
        "name": name,
        "ready": ready,
        "restartCount": restarts,
        "lastState": last or {},
        "state": {"waiting": waiting} if waiting else {"running": {"startedAt": iso(600)}},
    }


def oom(ago=120, limit="100Mi"):
    return {"terminated": {"reason": "OOMKilled", "exitCode": 137, "startedAt": iso(ago + 30), "finishedAt": iso(ago)}}


def dns_pod(
    n="coredns-5d78c9869d-aaaaa",
    *,
    ready=True,
    age=86400 * 30,
    statuses=None,
    phase="Running",
    node="node-1",
    limit="170Mi",
    labels=None,
    ns="kube-system",
    ready_since=None,
):
    cond = [{"type": "Ready", "status": "True" if ready else "False", "lastTransitionTime": iso(ready_since or age)}]
    return {
        "metadata": {
            "name": n,
            "namespace": ns,
            "creationTimestamp": iso(age),
            "labels": {"k8s-app": "kube-dns"} if labels is None else labels,
            "ownerReferences": [{"kind": "ReplicaSet", "name": n.rsplit("-", 1)[0]}],
        },
        "spec": {"nodeName": node, "containers": [{"name": "coredns", "resources": {"limits": {"memory": limit}}}]},
        "status": {
            "phase": phase,
            "conditions": cond,
            "containerStatuses": statuses if statuses is not None else [container(ready)],
        },
    }


def coredns_deploy(replicas=2, ready=2, n="coredns"):
    return {
        "metadata": {"name": n, "namespace": "kube-system", "labels": {"k8s-app": "kube-dns"}},
        "spec": {"replicas": replicas},
        "status": {"replicas": replicas, "readyReplicas": ready},
    }


def kube_dns_service(slices=2, ready=True):
    svc = {
        "metadata": {
            "name": "kube-dns",
            "namespace": "kube-system",
            "creationTimestamp": iso(86400 * 30),
            "labels": {"k8s-app": "kube-dns"},
        },
        "spec": {
            "clusterIP": "10.96.0.10",
            "selector": {"k8s-app": "kube-dns"},
            "ports": [{"name": "dns", "port": 53, "protocol": "UDP"}],
        },
    }
    eps = [{"addresses": [f"10.244.0.{i + 2}"], "conditions": {"ready": ready}} for i in range(slices)]
    es = {
        "metadata": {
            "name": "kube-dns-x7k2p",
            "namespace": "kube-system",
            "labels": {"kubernetes.io/service-name": "kube-dns"},
        },
        "endpoints": eps,
    }
    return svc, es


def nodes(count=3, ready=True):
    return [
        {
            "metadata": {"name": f"node-{i + 1}", "creationTimestamp": iso(86400 * 30)},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "Unknown"}]},
        }
        for i in range(count)
    ]


def healthy(**kw) -> Snapshot:
    svc, es = kube_dns_service()
    objs = {
        "pods": [
            dns_pod("coredns-5d78c9869d-aaaaa", node="node-1"),
            dns_pod("coredns-5d78c9869d-bbbbb", node="node-2"),
        ],
        "deployments": [coredns_deploy()],
        "services": [svc],
        "endpointslices": [es],
        "nodes": nodes(),
        "events": [],
        "configmaps": [],
        "daemonsets": [],
    }
    objs.update(kw.pop("objects", {}))
    return Snapshot(objects=objs, now=NOW, **kw)


def metric(value, **labels):
    return [{"metric": labels, "value": [NOW, str(value)]}]


# ── healthy look-alikes ──────────────────────────────────────────────────────


def test_a_healthy_cluster_is_silent():
    assert mine(healthy()) == []


def test_single_node_clusters_and_managed_clusters_are_silent():
    one = healthy(objects={"nodes": nodes(1), "pods": [dns_pod()], "deployments": [coredns_deploy(1, 1)]})
    assert mine(one) == []  # kind, minikube: one node, one CoreDNS pod, nothing to say
    gke = healthy(
        objects={
            "deployments": [coredns_deploy(2, 2, "kube-dns")],
            "pods": [dns_pod("kube-dns-7c976ddbdb-aaaaa"), dns_pod("kube-dns-7c976ddbdb-bbbbb")],
        }
    )
    assert mine(gke) == []


def test_missing_and_null_fields_never_crash_or_accuse():
    junk = {
        "pods": [{}, {"metadata": None, "status": None, "spec": None}, {"metadata": {"namespace": "kube-system"}}],
        "deployments": [{}],
        "services": [{}, {"metadata": {"name": "kube-dns", "namespace": "kube-system"}}],
        "endpointslices": [{}],
        "nodes": [{}],
        "events": [{}],
        "daemonsets": [{}],
        "configmaps": [{}],
    }
    assert mine(Snapshot(objects=junk, now=NOW)) == []
    assert mine(Snapshot(objects={k: [] for k in junk}, now=NOW)) == []
    assert mine(Snapshot(now=NOW, metrics={"dns_servfail": [{}], "dns_p99": [{"value": None}]})) == []


# ── dns_pods_down ────────────────────────────────────────────────────────────


def test_outage_zalando_coredns_oomkilled_with_a_100mi_limit():
    """The Zalando outage (7 Jan 2019): a query spike OOM-killed every CoreDNS pod, which kept dying at the 100Mi
    limit. The API shows all of it while it lasts: restarts, lastState OOMKilled, the limit, and the kube-dns Service
    with endpoints that are not ready. It would not show the cause of the spike or the Node.js client's lack of DNS
    caching: those are in the application."""
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off 5m0s restarting failed container=coredns"}
    pods = [
        dns_pod(
            f"coredns-6cbb6646c9-{s}",
            ready=False,
            limit="100Mi",
            node=f"node-{i + 1}",
            statuses=[container(False, 14, oom(), waiting)],
        )
        for i, s in enumerate(["aaaaa", "bbbbb", "ccccc"])
    ]
    svc, es = kube_dns_service(3, ready=False)
    snap = healthy(
        objects={"pods": pods, "deployments": [coredns_deploy(3, 0)], "services": [svc], "endpointslices": [es]},
        metrics={"pod_memory_of_limit": metric(0.99, namespace="kube-system", pod="coredns-6cbb6646c9-aaaaa")},
    )
    found = mine(snap)
    assert [f.check for f in found] == ["dns_pods_down"]  # one root cause, one finding
    f = found[0]
    assert f.severity == "broken" and f.area == "dns" and f.ref == "kube-system/deployment/coredns"
    assert "down" in f.title and "OOMKilled" in f.title
    text = " ".join(f.evidence + [f.cause, f.next_step])
    assert "100Mi" in text and "OOMKilled" in text and "14" in text
    assert "memory limit" in f.next_step and f.command.startswith("kubectl ") and len(f.evidence) <= 5


def test_one_of_two_pods_crashing_is_partly_down_not_an_outage():
    bad = dns_pod(
        "coredns-5d78c9869d-bbbbb",
        ready=False,
        statuses=[
            container(
                False,
                9,
                {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": iso(200)}},
                {"reason": "CrashLoopBackOff", "message": "back-off"},
            )
        ],
    )
    (f,) = mine(healthy(objects={"pods": [dns_pod(), bad]}))
    assert f.check == "dns_pods_down" and f.severity == "at_risk" and "1 of 2" in f.title and "partly" in f.title


def test_a_pod_oomkilled_recently_but_ready_again_is_at_risk():
    pods = [dns_pod(statuses=[container(True, 3, oom(ago=900))]), dns_pod("coredns-5d78c9869d-bbbbb")]
    (f,) = mine(healthy(objects={"pods": pods}))
    assert f.check == "dns_pods_down" and f.severity == "at_risk" and "OOMKilled" in f.title


def test_an_old_restart_after_a_node_reboot_is_not_a_finding():
    old = {"terminated": {"reason": "Error", "exitCode": 255, "finishedAt": iso(86400 * 3)}}
    one = {"terminated": {"reason": "Error", "exitCode": 255, "finishedAt": iso(600)}}
    pods = [
        dns_pod(statuses=[container(True, 5, old)]),
        dns_pod("coredns-5d78c9869d-bbbbb", statuses=[container(True, 1, one)]),
    ]
    assert mine(healthy(objects={"pods": pods})) == []


def test_young_pods_leftover_evicted_pods_and_terminating_pods_are_normal():
    young = dns_pod(
        "coredns-5d78c9869d-ccccc",
        ready=False,
        age=60,
        statuses=[container(False, 0, None, {"reason": "ContainerCreating"})],
        phase="Pending",
    )
    evicted = dns_pod("coredns-5d78c9869d-ddddd", ready=False, phase="Failed", statuses=[])
    ending = dns_pod("coredns-5d78c9869d-eeeee", ready=False)
    ending["metadata"]["deletionTimestamp"] = iso(5)
    assert (
        mine(healthy(objects={"pods": [dns_pod(), dns_pod("coredns-5d78c9869d-bbbbb"), young, evicted, ending]})) == []
    )


def test_running_but_not_ready_for_a_while_is_down():
    pods = [dns_pod(ready=False, ready_since=1800), dns_pod("coredns-5d78c9869d-bbbbb", ready=False, ready_since=1800)]
    (f,) = mine(healthy(objects={"pods": pods}))
    assert f.check == "dns_pods_down" and f.severity == "broken" and "not ready" in f.cause


def test_pods_that_cannot_be_scheduled_count_as_down():
    pending = dns_pod("coredns-5d78c9869d-bbbbb", ready=False, phase="Pending", node="", statuses=[])
    pending["spec"].pop("nodeName")
    pending["status"]["conditions"] = [
        {
            "type": "PodScheduled",
            "status": "False",
            "reason": "Unschedulable",
            "message": "0/3 nodes are available: 3 Insufficient memory.",
        }
    ]
    (f,) = mine(healthy(objects={"pods": [dns_pod(), pending]}))
    assert f.severity == "at_risk" and "0/3 nodes" in " ".join(f.evidence)


def test_dns_scaled_to_zero_or_without_pods_is_broken():
    (f,) = mine(healthy(objects={"pods": [], "deployments": [coredns_deploy(0, 0)]}))
    assert f.check == "dns_pods_down" and f.severity == "broken" and "scaled to 0" in f.title
    (g,) = mine(healthy(objects={"pods": [], "deployments": [coredns_deploy(2, 0)]}))
    assert g.severity == "broken" and "no DNS pods" in g.title


def test_a_cluster_without_visible_dns_workload_says_nothing():
    assert mine(healthy(objects={"pods": [], "deployments": [], "services": [], "endpointslices": []})) == []


# ── dns_service_no_endpoints ─────────────────────────────────────────────────


def test_dns_service_selecting_nothing_has_no_endpoints():
    pods = [dns_pod(labels={"k8s-app": "coredns"}), dns_pod("coredns-5d78c9869d-bbbbb", labels={"k8s-app": "coredns"})]
    svc, es = kube_dns_service(0)
    (f,) = mine(healthy(objects={"pods": pods, "services": [svc], "endpointslices": [es]}))
    assert f.check == "dns_service_no_endpoints" and f.severity == "broken" and "selector" in f.cause
    assert "k8s-app=kube-dns" in " ".join(f.evidence)


def test_dns_service_with_ready_pods_but_no_endpoints_is_reported_once_settled():
    svc, es = kube_dns_service(0)
    (f,) = mine(healthy(objects={"services": [svc], "endpointslices": [es]}))
    assert f.check == "dns_service_no_endpoints" and "Ready" in f.cause
    fresh = [dns_pod(ready_since=30), dns_pod("coredns-5d78c9869d-bbbbb", ready_since=30)]
    assert mine(healthy(objects={"services": [svc], "endpointslices": [es], "pods": fresh})) == []


def test_dns_service_endpoints_are_the_pods_check_when_the_pods_are_what_is_wrong():
    svc, es = kube_dns_service(2, ready=False)
    pods = [dns_pod(ready=False, ready_since=1800), dns_pod("coredns-5d78c9869d-bbbbb", ready=False, ready_since=1800)]
    assert [f.check for f in mine(healthy(objects={"services": [svc], "endpointslices": [es], "pods": pods}))] == [
        "dns_pods_down"
    ]


# ── dns_memory_near_limit ────────────────────────────────────────────────────


def test_dns_memory_near_its_limit_is_at_risk():
    m = {
        "pod_memory_of_limit": [
            {
                "metric": {"namespace": "kube-system", "pod": "coredns-5d78c9869d-aaaaa", "container": "coredns"},
                "value": [NOW, "0.93"],
            },
            {"metric": {"namespace": "default", "pod": "web-1", "container": "web"}, "value": [NOW, "0.99"]},
            {"metric": {"namespace": "kube-system", "pod": "coredns-5d78c9869d-bbbbb"}, "value": [NOW, "0.4"]},
        ]
    }
    (f,) = mine(healthy(metrics=m))
    assert (
        f.check == "dns_memory_near_limit"
        and f.severity == "at_risk"
        and "93%" in f.title
        and "170Mi" in " ".join(f.evidence)
    )
    assert "web-1" not in " ".join(f.evidence)


def test_dns_memory_is_unknown_without_metrics_and_fine_when_low():
    assert mine(healthy()) == []
    assert (
        mine(
            healthy(
                metrics={"pod_memory_of_limit": metric(0.5, namespace="kube-system", pod="coredns-5d78c9869d-aaaaa")}
            )
        )
        == []
    )


# ── dns_single_replica ───────────────────────────────────────────────────────


def test_one_dns_pod_on_a_multi_node_cluster_is_a_notice():
    snap = healthy(objects={"pods": [dns_pod()], "deployments": [coredns_deploy(1, 1)]})
    (f,) = mine(snap)
    assert f.check == "dns_single_replica" and f.severity == "notice" and "3 nodes" in f.title
    with_autoscaler = healthy(
        objects={"pods": [dns_pod()], "deployments": [coredns_deploy(1, 1), coredns_deploy(1, 1, "dns-autoscaler")]}
    )
    assert mine(with_autoscaler) == []


# ── dns_errors ───────────────────────────────────────────────────────────────


def test_servfail_rate_and_slow_answers_from_metrics():
    broken = mine(healthy(metrics={"dns_servfail": metric(0.35)}))
    assert [f.check for f in broken] == ["dns_errors"] and broken[0].severity == "broken" and "35%" in broken[0].title
    (f,) = mine(healthy(metrics={"dns_servfail": metric(0.07)}))
    assert f.severity == "at_risk"
    (g,) = mine(healthy(metrics={"dns_p99": metric(1.8)}))
    assert g.severity == "at_risk" and "1.8" in g.title
    (both,) = mine(healthy(metrics={"dns_servfail": metric(0.08), "dns_p99": metric(2.0)}))
    assert "SERVFAIL" in " ".join(both.evidence) and "p99" in " ".join(both.evidence)


def test_normal_dns_metrics_and_no_metrics_are_silent():
    assert mine(healthy(metrics={"dns_servfail": metric(0.002), "dns_p99": metric(0.012)})) == []
    assert mine(healthy(metrics={"dns_servfail": [], "dns_p99": [{"metric": {}, "value": [NOW, "NaN"]}]})) == []


# ── dns_forwarding_loop ──────────────────────────────────────────────────────

LOOP = (
    '[FATAL] plugin/loop: Loop (127.0.0.1:38041 -> :53) detected for zone ".", see '
    'https://coredns.io/plugins/loop#troubleshooting. Query: "HINFO 4547991504243258144.3688648895315093531."'
)


def test_a_corefile_forwarding_loop_in_the_pod_status_is_one_specific_finding():
    last = {"terminated": {"reason": "Error", "exitCode": 1, "message": LOOP, "finishedAt": iso(90)}}
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off 2m40s restarting failed container=coredns"}
    pods = [
        dns_pod(f"coredns-5d78c9869d-{s}", ready=False, statuses=[container(False, 6, last, waiting)])
        for s in ("aaaaa", "bbbbb")
    ]
    found = mine(healthy(objects={"pods": pods, "deployments": [coredns_deploy(2, 0)]}))
    assert [f.check for f in found] == ["dns_forwarding_loop"]
    f = found[0]
    assert (
        f.severity == "broken"
        and "forward" in f.title
        and "resolv.conf" in f.next_step
        and "Loop" in " ".join(f.evidence)
    )


def test_a_forwarding_loop_seen_only_in_an_event():
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off"}
    pods = [dns_pod(ready=False, statuses=[container(False, 4, None, waiting)]), dns_pod("coredns-5d78c9869d-bbbbb")]
    event = {
        "involvedObject": {"kind": "Pod", "name": "coredns-5d78c9869d-aaaaa", "namespace": "kube-system"},
        "reason": "BackOff",
        "message": LOOP,
        "lastTimestamp": iso(60),
    }
    assert by(mine(healthy(objects={"pods": pods, "events": [event]})), "dns_forwarding_loop")


def test_a_crash_that_is_not_a_loop_is_not_called_one():
    last = {
        "terminated": {
            "reason": "Error",
            "exitCode": 1,
            "message": "[FATAL] plugin/reload: Corefile:5 - Error during parsing",
            "finishedAt": iso(90),
        }
    }
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off"}
    pods = [dns_pod(ready=False, statuses=[container(False, 6, last, waiting)]), dns_pod("coredns-5d78c9869d-bbbbb")]
    found = mine(healthy(objects={"pods": pods}))
    assert [f.check for f in found] == ["dns_pods_down"] and "Corefile" in " ".join(found[0].evidence)


# ── dns_nodelocal_down ───────────────────────────────────────────────────────


def local_pod(node, ready=True, age=86400, ready_since=None, phase="Running"):
    p = dns_pod(
        f"node-local-dns-{node}",
        ready=ready,
        age=age,
        node=node,
        labels={"k8s-app": "node-local-dns"},
        ready_since=ready_since,
    )
    p["metadata"]["ownerReferences"] = [{"kind": "DaemonSet", "name": "node-local-dns"}]
    p["status"]["phase"] = phase
    return p


def test_nodelocal_dns_pods_down_on_some_nodes():
    snap = healthy(
        objects={
            "pods": healthy().get("pods")
            + [local_pod("node-1"), local_pod("node-2", False, ready_since=3600), local_pod("node-3")]
        }
    )
    (f,) = mine(snap)
    assert f.check == "dns_nodelocal_down" and f.severity == "at_risk" and "node-2" in f.title and "1 of 3" in f.title


def test_nodelocal_dns_down_everywhere_is_broken():
    pods = [local_pod(f"node-{i}", False, ready_since=3600) for i in (1, 2, 3)]
    (f,) = mine(healthy(objects={"pods": healthy().get("pods") + pods}))
    assert f.severity == "broken"


def test_nodelocal_pods_on_dead_nodes_or_just_started_are_not_this_checks_business():
    ns = nodes(3)
    ns[1]["status"]["conditions"] = [{"type": "Ready", "status": "Unknown"}]
    pods = [local_pod("node-1"), local_pod("node-2", False, ready_since=3600), local_pod("node-3", False, age=60)]
    assert mine(healthy(objects={"pods": healthy().get("pods") + pods, "nodes": ns})) == []


def test_outage_preply_stale_conntrack_after_a_coredns_scale_down_is_not_visible_in_the_api():
    """Preply (28 Feb 2020): the CoreDNS autoscaler took the Deployment from 3 to 2 pods, kube-proxy failed to delete
    the conntrack entries for the removed pod, so some clients kept sending DNS to an address with nothing behind it.
    The API holds only the scale-down event and a healthy Service with 2 ready endpoints: nothing marks stale entries
    (they live in each node's kernel; the evidence was kube-proxy's log line). So no check may claim to see it."""
    event = {
        "involvedObject": {"kind": "Deployment", "name": "coredns", "namespace": "kube-system"},
        "reason": "ScalingReplicaSet",
        "message": "Scaled down replica set coredns-6cbb6646c9 to 2",
        "type": "Normal",
        "lastTimestamp": iso(300),
    }
    snap = healthy(
        objects={"events": [event], "deployments": [coredns_deploy(2, 2), coredns_deploy(1, 1, "coredns-autoscaler")]}
    )
    assert mine(snap) == []
