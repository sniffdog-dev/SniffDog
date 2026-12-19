"""Control plane checks: webhooks, aggregated APIs, API server health and metrics, static pods, namespaces, events."""

from datetime import datetime, timezone

from backend.harness.casualties import ts
from backend.harness.checks import control_plane as cp
from backend.harness.checks.base import Snapshot

NOW = ts("2026-12-18T12:00:00Z")


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def found(fn, snap):
    return list(fn(snap))


def snap(**objects):
    metrics = objects.pop("metrics", {})
    health = objects.pop("health", {})
    version = objects.pop("version", "")
    return Snapshot(objects=objects, metrics=metrics, health=health, version=version, now=NOW)


def vec(value, **labels):
    return {"metric": labels, "value": [NOW, str(value)]}


# ── admission webhooks ───────────────────────────────────────────────────────

DAY = 86400


def svc(ns, name, selector=None, ports=None, type_="ClusterIP"):
    return {
        "metadata": {"namespace": ns, "name": name},
        "spec": {"type": type_, "selector": selector, "ports": ports or [{"port": 443, "targetPort": 8443}]},
    }


def eslice(ns, service, ready):
    """EndpointSlice with one endpoint per entry of ``ready`` (True, False or None for "not said")."""
    eps = [{"addresses": [f"10.0.0.{i}"], "conditions": {} if r is None else {"ready": r}} for i, r in enumerate(ready)]
    return {
        "metadata": {"namespace": ns, "name": f"{service}-abc", "labels": {"kubernetes.io/service-name": service}},
        "endpoints": eps,
    }


def pod(ns, name, labels, ready=True, phase="Running"):
    return {
        "metadata": {"namespace": ns, "name": name, "labels": labels, "creationTimestamp": iso(DAY)},
        "status": {"phase": phase, "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
    }


def hook(
    name="validation.gatekeeper.sh",
    ns="gatekeeper-system",
    service="gatekeeper-webhook-service",
    *,
    policy="Fail",
    resources=("*",),
    operations=("CREATE", "UPDATE"),
    timeout=None,
    ns_selector=None,
    url=None,
    port=None,
    groups=("*",),
    extra=None,
):
    client = (
        {"url": url}
        if url
        else {"service": {"namespace": ns, "name": service, "path": "/v1/admit", **({"port": port} if port else {})}}
    )
    h = {
        "name": name,
        "clientConfig": client,
        "failurePolicy": policy,
        "sideEffects": "None",
        "rules": [
            {
                "apiGroups": list(groups),
                "apiVersions": ["*"],
                "operations": list(operations),
                "resources": list(resources),
            }
        ],
    }
    if timeout is not None:
        h["timeoutSeconds"] = timeout
    if ns_selector is not None:
        h["namespaceSelector"] = ns_selector
    return {**h, **(extra or {})}


def config(name, hooks, kind="validating", age=DAY):
    return {"metadata": {"name": name, "creationTimestamp": iso(age)}, "webhooks": hooks}


def namespaces(*names, labels=None):
    return [
        {"metadata": {"name": n, "labels": {"kubernetes.io/metadata.name": n, **(labels or {}).get(n, {})}}}
        for n in names
    ]


def webhook_snap(vwc=(), mwc=(), services=(), slices=(), nss=None, pods=()):
    return snap(
        validatingwebhookconfigurations=list(vwc),
        mutatingwebhookconfigurations=list(mwc),
        services=list(services),
        endpointslices=list(slices),
        pods=list(pods),
        namespaces=nss if nss is not None else namespaces("default", "kube-system", "gatekeeper-system"),
    )


def test_webhook_without_ready_endpoints_blocks_writes():
    s = webhook_snap(
        vwc=[config("gatekeeper", [hook(timeout=3)])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"app": "gatekeeper"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False, False])],
        pods=[
            pod("gatekeeper-system", "gk-1", {"app": "gatekeeper"}, ready=False),
            pod("gatekeeper-system", "gk-2", {"app": "gatekeeper"}, ready=False),
        ],
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    assert (f.severity, f.area, f.ref) == ("broken", "control_plane", "validatingwebhookconfiguration/gatekeeper")
    assert "no ready endpoints" in f.title and "gatekeeper-webhook-service" in f.title
    text = " ".join([f.title, f.cause, f.next_step, *f.evidence])
    assert "failurePolicy Fail" in text and "CREATE" in text and "all resources" in text
    assert "kube-system" in text and "its own namespace" in text.lower() or "gatekeeper-system" in text
    assert "0 of 2" in text and "3s" in text and f.command and f.command.startswith("kubectl")


def test_webhook_whose_service_is_missing():
    s = webhook_snap(
        vwc=[config("old", [hook("v.old.io", "old", "old-svc", resources=["pods"])])],
        nss=namespaces("default", "kube-system", "old"),
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    assert f.severity == "broken" and "does not exist" in (f.title + f.cause) and "pods" in f.cause + f.title


def test_webhook_service_without_the_port_it_calls():
    s = webhook_snap(
        vwc=[config("c", [hook(port=9443)])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [True])],
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    assert "9443" in " ".join([f.title, f.cause, *f.evidence])


def test_webhook_with_ready_endpoints_is_silent():
    s = webhook_snap(
        vwc=[config("gatekeeper", [hook()])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"app": "gk"})],
        slices=[
            eslice("gatekeeper-system", "gatekeeper-webhook-service", [True, False]),
            eslice("gatekeeper-system", "other", [False]),
        ],
    )
    assert found(cp.admission_webhook_unreachable, s) == []
    # an endpoint that does not say "ready" is ready (that is what the API means)
    s.objects["endpointslices"] = [eslice("gatekeeper-system", "gatekeeper-webhook-service", [None])]
    assert found(cp.admission_webhook_unreachable, s) == []


def test_failure_policy_ignore_only_slows_writes():
    broad = webhook_snap(
        vwc=[config("c", [hook(policy="Ignore", resources=["pods"], timeout=10)])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, broad)
    assert f.severity == "at_risk" and "slow" in (f.title + f.cause).lower() and "Ignore" in " ".join(f.evidence)
    assert "not block" in f.cause or "lets" in f.cause or "proceed" in f.cause
    narrow = webhook_snap(
        vwc=[config("c", [hook(policy="Ignore", resources=["certificates"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    assert [x.severity for x in found(cp.admission_webhook_unreachable, narrow)] == ["notice"]


def test_namespace_selector_that_spares_kube_system_is_said():
    sel = {
        "matchExpressions": [
            {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kube-system", "gatekeeper-system"]}
        ]
    }
    s = webhook_snap(
        vwc=[config("c", [hook(ns_selector=sel, resources=["pods"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    text = " ".join([f.title, f.cause, f.next_step, *f.evidence])
    assert "kube-system" not in text.replace("excludes kube-system", "") and "deadlock" not in text.lower()
    assert "default" in text


def test_webhook_that_matches_no_namespace_blocks_nothing():
    sel = {"matchLabels": {"policy": "enforced"}}
    s = webhook_snap(
        vwc=[config("c", [hook(ns_selector=sel)])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    assert found(cp.admission_webhook_unreachable, s) == []


def test_webhook_on_connect_only_and_cluster_scoped_rules_are_described():
    s = webhook_snap(
        mwc=[config("m", [hook(resources=["pods/exec"], operations=["CONNECT"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    assert f.ref == "mutatingwebhookconfiguration/m" and "pods/exec" in " ".join([f.title, f.cause, *f.evidence])
    assert "CONNECT" in " ".join([f.cause, *f.evidence])


def test_webhooks_with_a_url_or_just_created_or_empty_are_left_alone():
    s = webhook_snap(
        vwc=[
            config("external", [hook(url="https://policy.example.com/admit")]),
            config("fresh", [hook()], age=60),
            {"metadata": {"name": "empty"}},
            {"webhooks": None},
            {},
        ]
    )
    assert found(cp.admission_webhook_unreachable, s) == []
    assert found(cp.admission_webhook_unreachable, snap()) == []


def test_two_webhooks_one_service_are_one_finding():
    s = webhook_snap(
        vwc=[config("gk", [hook("a.gk.sh"), hook("b.gk.sh", resources=["namespaces"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    assert "a.gk.sh" in " ".join(f.evidence + [f.title, f.cause]) and len(f.evidence) <= 5


def test_slow_webhook_is_named_with_its_timeout():
    s = snap(
        validatingwebhookconfigurations=[config("c", [hook("slow.example.io", timeout=10), hook("fast.example.io")])],
        mutatingwebhookconfigurations=[],
        metrics={"webhook_p99": [vec(7.2, name="slow.example.io"), vec(0.01, name="fast.example.io")]},
    )
    [f] = found(cp.admission_webhook_slow, s)
    assert f.severity == "at_risk" and "slow.example.io" in f.title and "10s" in " ".join(f.evidence)
    s.metrics["webhook_p99"] = [vec(9.8, name="slow.example.io")]
    [f] = found(cp.admission_webhook_slow, s)  # nearly at the timeout: still only slow, p99 does not say "rejected"
    assert f.severity == "at_risk" and "rejected" not in f.cause
    s.metrics["webhook_p99"] = [vec(0.4, name="slow.example.io")]
    assert found(cp.admission_webhook_slow, s) == [] and found(cp.admission_webhook_slow, snap()) == []


def test_outage_jetstack_an_admission_webhook_stopped_a_gke_upgrade():
    """A020. The OPA validating webhook matched everything, including the extension-apiserver-authentication ConfigMap
    in kube-system that the API server writes in its ca-registration start hook, and its backend did not answer.
    The API server was intermittently timing out, so a snapshot only works in the windows when it answers: then the
    webhook, its Service without endpoints, the failing start hook and slow writes are all there to read."""
    opa_hook = hook(
        "validating-webhook.openpolicyagent.org",
        "opa",
        "opa",
        timeout=30,
        groups=["*"],
        resources=["*"],
        operations=["CREATE", "UPDATE"],
    )
    s = snap(
        validatingwebhookconfigurations=[config("opa-validating-webhook", [opa_hook], age=3 * DAY)],
        mutatingwebhookconfigurations=[],
        services=[svc("opa", "opa", {"app": "opa"})],
        endpointslices=[eslice("opa", "opa", [False])],
        pods=[pod("opa", "opa-6c8-xk2", {"app": "opa"}, ready=False)],
        namespaces=namespaces("default", "kube-system", "opa"),
        health={"ping": "ok", "etcd": "ok", "poststarthook/ca-registration": "failed: reason withheld"},
        metrics={"api_p99": [vec(29.9, verb="POST"), vec(30.0, verb="PUT"), vec(0.05, verb="GET")]},
    )
    [hook_f] = found(cp.admission_webhook_unreachable, s)
    assert hook_f.severity == "broken" and hook_f.ref == "validatingwebhookconfiguration/opa-validating-webhook"
    text = " ".join([hook_f.title, hook_f.cause, hook_f.next_step, *hook_f.evidence])
    assert "kube-system" in text and "30s" in text and "opa" in text
    assert "api server" in text.lower() and ("deadlock" in text.lower() or "lock" in text.lower())
    [health_f] = found(cp.apiserver_health_failing, s)
    assert "poststarthook/ca-registration" in health_f.title and "webhook" in " ".join(
        health_f.evidence + [health_f.cause]
    )
    [slow] = found(cp.apiserver_slow, s)
    assert "POST" in slow.title + " ".join(slow.evidence)


# ── aggregated APIs ──────────────────────────────────────────────────────────


def apiservice(
    name,
    svc_ns="kube-system",
    svc_name="metrics-server",
    available="False",
    reason="MissingEndpoints",
    message='endpoints for service/metrics-server in "kube-system" have no addresses with port name "https"',
    since=3600,
    local=False,
):
    spec = {"group": name.split(".", 1)[1], "version": name.split(".", 1)[0]}
    if not local:
        spec["service"] = {"namespace": svc_ns, "name": svc_name, "port": 443}
    cond = {
        "type": "Available",
        "status": available,
        "lastTransitionTime": iso(since),
        "reason": reason,
        "message": message,
    }
    return {"metadata": {"name": name, "creationTimestamp": iso(DAY)}, "spec": spec, "status": {"conditions": [cond]}}


def hpa(name, kind="Resource"):
    return {
        "metadata": {"namespace": "default", "name": name},
        "spec": {"metrics": [{"type": kind, "resource": {"name": "cpu"}}]},
    }


def test_metrics_apiservice_down_says_what_stops_working():
    s = snap(
        apiservices=[apiservice("v1beta1.metrics.k8s.io"), apiservice("v1.apps", local=True, available="True")],
        horizontalpodautoscalers=[hpa("web"), hpa("api"), hpa("queue", "External")],
    )
    [f] = found(cp.apiservice_unavailable, s)
    assert f.severity == "broken" and f.ref == "apiservice/v1beta1.metrics.k8s.io"
    text = " ".join([f.title, f.cause, f.next_step, *f.evidence])
    assert "kubectl top" in text and "2 HorizontalPodAutoscalers" in text and "metrics-server" in text
    assert "MissingEndpoints" in text and f.command


def test_apiservice_unreachable_is_a_network_cause_not_a_missing_pod():
    msg = (
        "failing or missing response from https://10.0.3.7:4443/apis/metrics.k8s.io/v1beta1: Get "
        '"https://10.0.3.7:4443/apis/metrics.k8s.io/v1beta1": dial tcp 10.0.3.7:4443: i/o timeout'
    )
    [f] = found(
        cp.apiservice_unavailable,
        snap(apiservices=[apiservice("v1beta1.metrics.k8s.io", reason="FailedDiscoveryCheck", message=msg)]),
    )
    assert "reach" in f.cause.lower() and "i/o timeout" in " ".join(f.evidence)


def test_two_apiservices_behind_one_service_are_one_finding():
    s = snap(
        apiservices=[
            apiservice("v1beta1.custom.metrics.k8s.io", "monitoring", "prometheus-adapter"),
            apiservice("v1beta1.external.metrics.k8s.io", "monitoring", "prometheus-adapter"),
        ]
    )
    [f] = found(cp.apiservice_unavailable, s)
    assert "custom.metrics.k8s.io" in f.title + f.cause and "external.metrics.k8s.io" in " ".join(
        f.evidence + [f.cause]
    )


def test_healthy_new_and_malformed_apiservices_are_silent():
    s = snap(
        apiservices=[
            apiservice("v1beta1.metrics.k8s.io", available="True", reason="Passed", message="ok"),
            apiservice("v1beta1.custom.metrics.k8s.io", since=60),
            {"metadata": {"name": "v1.broken"}},
            {},
            {"spec": None, "status": None},
        ]
    )
    assert found(cp.apiservice_unavailable, s) == [] and found(cp.apiservice_unavailable, snap()) == []


# ── API server health ────────────────────────────────────────────────────────


def test_failing_readyz_entries_are_named():
    [f] = found(
        cp.apiserver_health_failing,
        snap(
            health={
                "ping": "ok",
                "etcd": "failed: reason withheld",
                "informer-sync": "ok",
                "poststarthook/rbac/bootstrap-roles": "failed: reason withheld",
            }
        ),
    )
    assert f.severity == "broken" and "etcd" in f.title and "poststarthook/rbac/bootstrap-roles" in f.title
    assert "etcd" in f.cause and len(f.evidence) <= 5 and f.command


def test_healthy_or_unknown_health_is_silent():
    assert found(cp.apiserver_health_failing, snap(health={"ping": "ok", "etcd": "ok", "log": "OK"})) == []
    assert found(cp.apiserver_health_failing, snap()) == []


# ── metrics ──────────────────────────────────────────────────────────────────


def test_api_error_rate():
    assert found(cp.apiserver_errors, snap()) == []
    assert found(cp.apiserver_errors, snap(metrics={"api_errors": [vec(0.0004)]})) == []
    assert found(cp.apiserver_errors, snap(metrics={"api_errors": [vec("NaN")]})) == []
    [f] = found(cp.apiserver_errors, snap(metrics={"api_errors": [vec(0.02)]}))
    assert f.severity == "at_risk" and "2.0%" in f.title
    [f] = found(cp.apiserver_errors, snap(metrics={"api_errors": [vec(0.3)]}))
    assert f.severity == "broken" and "30%" in f.title


def test_api_latency_by_verb():
    healthy = snap(metrics={"api_p99": [vec(0.08, verb="GET"), vec(0.3, verb="POST"), vec(4.0, verb="LIST")]})
    assert found(cp.apiserver_slow, healthy) == [] and found(cp.apiserver_slow, snap()) == []
    [f] = found(cp.apiserver_slow, snap(metrics={"api_p99": [vec(3.5, verb="PATCH"), vec(0.1, verb="GET")]}))
    assert f.severity == "at_risk" and "PATCH" in f.title and "3.5s" in " ".join(f.evidence)
    [f] = found(cp.apiserver_slow, snap(metrics={"api_p99": [vec(12, verb="POST")]}))
    assert f.severity == "broken"
    [f] = found(cp.apiserver_slow, snap(metrics={"api_p99": [vec(45, verb="LIST")]}))
    assert "LIST" in f.title


def test_etcd_disk_fsync():
    assert found(cp.etcd_slow_disk, snap(metrics={"etcd_fsync_p99": [vec(0.02)]})) == []
    assert found(cp.etcd_slow_disk, snap()) == []
    [f] = found(cp.etcd_slow_disk, snap(metrics={"etcd_fsync_p99": [vec(0.18)]}))
    assert f.severity == "at_risk" and "180ms" in f.title and "disk" in f.cause
    [f] = found(cp.etcd_slow_disk, snap(metrics={"etcd_fsync_p99": [vec(1.4)]}))
    assert f.severity == "broken"


def test_etcd_space():
    assert found(cp.etcd_space_low, snap(metrics={"etcd_db_used": [vec(0.4)]})) == []
    assert found(cp.etcd_space_low, snap()) == []
    [f] = found(cp.etcd_space_low, snap(metrics={"etcd_db_used": [vec(0.86)]}))
    assert f.severity == "at_risk" and "86%" in f.title and "read-only" in f.cause
    [f] = found(cp.etcd_space_low, snap(metrics={"etcd_db_used": [vec(1.0)]}))
    assert f.severity == "broken"


def test_one_resource_with_a_huge_object_count_is_named():
    assert (
        found(
            cp.etcd_object_bloat,
            snap(
                metrics={
                    "storage_objects": [vec(900, resource="pods"), vec(80000, resource="authrequests.dex.coreos.com")]
                }
            ),
        )
        == []
    )
    assert found(cp.etcd_object_bloat, snap(metrics={"storage_objects": [vec(5_000_000, resource="events")]})) == []
    assert found(cp.etcd_object_bloat, snap()) == []
    [f] = found(
        cp.etcd_object_bloat,
        snap(metrics={"storage_objects": [vec(900, resource="pods"), vec(150000, resource="configmaps")]}),
    )
    assert f.severity == "notice" and "configmaps" in f.title


def test_outage_fullstaq_dex_filled_etcd_with_auth_requests():
    """A016. Dex (kubernetes storage) wrote one AuthRequest custom resource per login and never expired them; listing
    them timed out and the masters died. The API shows the symptoms and, with the object-count metric, the culprit:
    slow LIST and writes, a full etcd and one CRD with hundreds of thousands of objects. Without that metric the
    culprit stays invisible (nothing in Events or the object lists says it), and with the API servers down there
    is nothing to read at all. After the 'fix' the dex namespace sat in Terminating."""
    s = snap(
        metrics={
            "api_p99": [vec(31.0, verb="LIST"), vec(2.5, verb="POST")],
            "etcd_db_used": [vec(0.93)],
            "etcd_fsync_p99": [vec(0.03)],
            "api_errors": [vec(0.12)],
            "storage_objects": [
                vec(1200, resource="pods"),
                vec(640000, resource="authrequests.dex.coreos.com"),
                vec(300, resource="configmaps"),
            ],
        },
        namespaces=[
            {
                "metadata": {"name": "dex", "deletionTimestamp": iso(2 * 3600)},
                "spec": {"finalizers": ["kubernetes"]},
                "status": {
                    "phase": "Terminating",
                    "conditions": [
                        {
                            "type": "NamespaceContentRemaining",
                            "status": "True",
                            "reason": "SomeResourcesRemain",
                            "message": "Some resources are remaining: authrequests.dex.coreos.com has 640000 "
                            "resource instances",
                        }
                    ],
                },
            }
        ],
    )
    [bloat] = found(cp.etcd_object_bloat, s)
    assert (
        bloat.severity == "at_risk"
        and "authrequests.dex.coreos.com" in bloat.title
        and "640000" in " ".join(bloat.evidence)
    )
    [space] = found(cp.etcd_space_low, s)
    assert "authrequests.dex.coreos.com" in " ".join(space.evidence + [space.cause])
    assert found(cp.apiserver_errors, s)[0].severity == "broken" and found(cp.apiserver_slow, s)
    [ns] = found(cp.namespace_stuck_terminating, s)
    assert "dex" in ns.title and "authrequests.dex.coreos.com" in " ".join(ns.evidence)
    assert found(cp.etcd_slow_disk, s) == []  # the disk was fine: do not blame it


# ── control-plane static pods ────────────────────────────────────────────────


def static_pod(
    component="etcd",
    node="cp1",
    *,
    restarts=0,
    waiting=None,
    exit_code=0,
    exit_reason="Completed",
    finished_ago=None,
    ready=True,
    ready_since=DAY,
    probe=None,
):
    cs = {
        "name": component,
        "ready": ready,
        "restartCount": restarts,
        "state": (
            {"waiting": {"reason": waiting, "message": "back-off 5m0s restarting failed container"}}
            if waiting
            else {"running": {"startedAt": iso(60)}}
        ),
    }
    if finished_ago is not None:
        cs["lastState"] = {
            "terminated": {"exitCode": exit_code, "reason": exit_reason, "finishedAt": iso(finished_ago)}
        }
    container = {"name": component, "image": f"registry.k8s.io/{component}:v1"}
    if probe:
        container["livenessProbe"] = probe
    return {
        "metadata": {
            "namespace": "kube-system",
            "name": f"{component}-{node}",
            "creationTimestamp": iso(DAY * 58),
            "labels": {"component": component, "tier": "control-plane"},
            "annotations": {"kubernetes.io/config.mirror": "d41d8cd9"},
            "ownerReferences": [{"kind": "Node", "name": node}],
        },
        "spec": {"nodeName": node, "containers": [container]},
        "status": {
            "phase": "Running",
            "containerStatuses": [cs],
            "conditions": [
                {"type": "Ready", "status": "True" if ready else "False", "lastTransitionTime": iso(ready_since)}
            ],
        },
    }


def pod_event(p, reason, message, ago=60, kind="Pod"):
    return {
        "metadata": {"namespace": p["metadata"]["namespace"], "name": f"{p['metadata']['name']}.{reason}"},
        "involvedObject": {"kind": kind, "name": p["metadata"]["name"], "namespace": p["metadata"]["namespace"]},
        "reason": reason,
        "message": message,
        "type": "Warning",
        "count": 3,
        "lastTimestamp": iso(ago),
    }


ETCD_PROBE = {
    "exec": {"command": ["/bin/sh", "-ec", "ETCDCTL_API=3 etcdctl --endpoints=https://[127.0.0.1]:2379 get foo"]},
    "failureThreshold": 8,
    "initialDelaySeconds": 15,
    "timeoutSeconds": 15,
}


def test_outage_nre_labs_etcd_restarted_by_its_own_liveness_probe():
    """A044. kubeadm's etcd static pod was killed about every two minutes by the kubelet, 183 restarts, while etcd
    itself was fine (exit 0, a clean SIGTERM) and the API server restarted with it. The pod list and its events show
    this whenever the API answers (it did for a minute or two after each restart); when it is down, as it was for
    most of that day, only the node (docker ps, the kubelet journal) shows it and no check can. The one-node
    version skew the author first suspected is within what Kubernetes supports (the nodes area says so)."""
    etcd = static_pod("etcd", "antidote-controller-4m3j", restarts=183, finished_ago=70, probe=ETCD_PROBE)
    api = static_pod(
        "kube-apiserver", "antidote-controller-4m3j", restarts=183, finished_ago=65, exit_code=1, exit_reason="Error"
    )
    sched = static_pod("kube-scheduler", "antidote-controller-4m3j", restarts=2, finished_ago=20 * DAY)
    nodes = [
        {"metadata": {"name": "antidote-worker-gt5t"}, "status": {"nodeInfo": {"kubeletVersion": "v1.11.3"}}},
        {"metadata": {"name": "antidote-controller-4m3j"}, "status": {"nodeInfo": {"kubeletVersion": "v1.12.1"}}},
    ]
    s = snap(
        pods=[etcd, api, sched],
        nodes=nodes,
        version="v1.12.1",
        events=[
            pod_event(etcd, "Unhealthy", "Liveness probe failed: command timed out"),
            pod_event(etcd, "Killing", "Container etcd failed liveness probe, will be restarted"),
        ],
    )
    [f] = found(cp.control_plane_pod_restarting, s)  # one node, one cause: the API server's restarts ride along
    assert f.ref == "pod/kube-system/etcd-antidote-controller-4m3j"
    text = " ".join([f.title, f.cause, f.next_step, *f.evidence])
    assert f.severity == "broken" and "liveness probe" in f.title and "183" in text and "kube-apiserver" in text
    assert "failureThreshold 8" in text and "exit code 0" in text and "probe" in f.cause
    assert f.command.startswith("kubectl -n kube-system logs") and "--previous" in f.command


def test_old_restarts_and_managed_control_planes_are_silent():
    healthy = static_pod("etcd", restarts=183, finished_ago=40 * DAY)
    assert found(cp.control_plane_pod_restarting, snap(pods=[healthy, static_pod("kube-apiserver")])) == []
    gke = snap(
        pods=[
            {
                "metadata": {
                    "namespace": "kube-system",
                    "name": "kube-proxy-gke-x",
                    "labels": {"component": "kube-proxy"},
                },
                "status": {
                    "containerStatuses": [
                        {"name": "kube-proxy", "restartCount": 30, "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
                    ]
                },
            }
        ]
    )
    assert found(cp.control_plane_pod_restarting, gke) == [] and found(cp.control_plane_pod_restarting, snap()) == []
    assert found(cp.control_plane_pod_restarting, snap(pods=[{}, {"metadata": None}, {"status": None}])) == []


def test_crash_looping_apiserver_and_oom_etcd():
    api = static_pod(
        "kube-apiserver", waiting="CrashLoopBackOff", restarts=9, finished_ago=40, exit_code=1, exit_reason="Error"
    )
    [f] = found(cp.control_plane_pod_restarting, snap(pods=[api]))
    assert (
        f.severity == "broken"
        and "kube-apiserver" in f.title
        and "CrashLoopBackOff" in " ".join(f.evidence + [f.title])
    )
    oom = static_pod(
        "etcd", restarts=5, finished_ago=100, exit_code=137, exit_reason="OOMKilled", ready=False, ready_since=60
    )
    [f] = found(cp.control_plane_pod_restarting, snap(pods=[oom]))
    assert "OOMKilled" in f.title + f.cause and "memory" in f.cause


def test_control_plane_pod_not_ready_for_a_while():
    [f] = found(
        cp.control_plane_pod_restarting, snap(pods=[static_pod("kube-scheduler", ready=False, ready_since=900)])
    )
    assert "not been ready" in f.title
    assert (
        found(cp.control_plane_pod_restarting, snap(pods=[static_pod("kube-scheduler", ready=False, ready_since=60)]))
        == []
    )


# ── namespaces stuck Terminating ─────────────────────────────────────────────


def terminating(name, conditions, ago=3600):
    return {
        "metadata": {"name": name, "deletionTimestamp": iso(ago)},
        "spec": {"finalizers": ["kubernetes"]},
        "status": {"phase": "Terminating", "conditions": conditions},
    }


def test_namespace_stuck_because_an_aggregated_api_is_down():
    discovery = {
        "type": "NamespaceDeletionDiscoveryFailure",
        "status": "True",
        "reason": "DiscoveryFailed",
        "message": "Discovery failed for some groups, 1 failing: unable to retrieve the complete list of "
        "server APIs: metrics.k8s.io/v1beta1: stale GroupVersion discovery: metrics.k8s.io/v1beta1",
    }
    s = snap(
        namespaces=[
            terminating("team-a", [discovery]),
            terminating("team-b", [discovery]),
            terminating("fresh", [discovery], ago=60),
            {"metadata": {"name": "default"}, "status": {"phase": "Active"}},
        ]
    )
    [f] = found(cp.namespace_stuck_terminating, s)
    assert f.severity == "at_risk" and "2 namespaces" in f.title and "metrics.k8s.io/v1beta1" in " ".join(f.evidence)
    assert "aggregated API" in f.cause and "fresh" not in " ".join([f.title, *f.evidence])


def test_namespace_stuck_on_finalizers_and_on_unknown():
    fin = {
        "type": "NamespaceFinalizersRemaining",
        "status": "True",
        "reason": "SomeFinalizersRemain",
        "message": "Some content in the namespace has finalizers remaining: finalizer.cert-manager.io in 2 "
        "resource instances",
    }
    ok = {
        "type": "NamespaceDeletionContentFailure",
        "status": "False",
        "reason": "ContentDeleted",
        "message": "All content successfully deleted",
    }
    got = found(cp.namespace_stuck_terminating, snap(namespaces=[terminating("a", [fin, ok]), terminating("b", [])]))
    assert len(got) == 2
    one = next(f for f in got if "finalizer.cert-manager.io" in " ".join(f.evidence))
    assert "finalizer" in one.cause and "force" in one.next_step.lower()
    assert found(cp.namespace_stuck_terminating, snap()) == []


# ── event storms ─────────────────────────────────────────────────────────────


def storm_event(obj, i, count, span=1800, reason="FailedMount", ns="prod"):
    return {
        "metadata": {"namespace": ns, "name": f"{obj}.{i}"},
        "involvedObject": {"kind": "Pod", "name": obj, "namespace": ns},
        "reason": reason,
        "type": "Warning",
        "message": 'MountVolume.SetUp failed for volume "data" : secret "db" not found',
        "count": count,
        "firstTimestamp": iso(span),
        "lastTimestamp": iso(5),
    }


def test_one_object_producing_most_of_the_events():
    events = [storm_event("web-0", 1, 2400), storm_event("web-0", 2, 1000, reason="Failed")]
    events += [storm_event(f"p{i}", 0, 2, ns="other") for i in range(30)]
    [f] = found(cp.event_storm, snap(events=events))
    assert f.severity == "notice" and "pod/prod/web-0" in f.title and "FailedMount" in " ".join(f.evidence)
    assert f.command.startswith("kubectl")


def test_an_ordinary_busy_cluster_has_no_event_storm():
    events = [storm_event(f"p{i}", 0, 40, ns="other") for i in range(80)]
    assert found(cp.event_storm, snap(events=events)) == []
    slow_loop = [storm_event("web-0", 1, 1500, span=3 * DAY)]  # 1500 events over three days is not a storm
    assert found(cp.event_storm, snap(events=slow_loop)) == []
    assert found(cp.event_storm, snap(events=[{}, {"involvedObject": None, "count": None}])) == []
    assert found(cp.event_storm, snap()) == []


# ── review fixes ─────────────────────────────────────────────────────────────


def node(name_, ready="True"):
    return {
        "metadata": {"name": name_},
        "status": {"conditions": [{"type": "Ready", "status": ready, "lastTransitionTime": iso(7200)}]},
    }


def test_ready_control_plane_pods_are_not_a_loop_because_of_a_lifetime_restart_count():
    """minikube started four times, kubeadm after reboots: every control-plane pod has restarts, ended minutes ago,
    and is Ready now. Nothing repeats, so nothing is wrong."""
    pods = [
        static_pod(c, "minikube", restarts=4, finished_ago=120, exit_code=255, exit_reason="Unknown")
        for c in ("etcd", "kube-apiserver", "kube-scheduler", "kube-controller-manager")
    ]
    assert found(cp.control_plane_pod_restarting, snap(pods=pods, nodes=[node("minikube")])) == []


def test_restarts_that_repeat_are_a_loop_when_not_ready_or_when_the_kubelet_keeps_killing_it():
    unready = static_pod("etcd", "cp1", restarts=4, finished_ago=120, ready=False, ready_since=60)
    [f] = found(cp.control_plane_pod_restarting, snap(pods=[unready]))
    assert f.severity == "broken" and "etcd" in f.title
    ready_but_killed = static_pod("etcd", "cp1", restarts=4, finished_ago=120)
    one_event = [pod_event(ready_but_killed, "Killing", "Container etcd failed liveness probe, will be restarted")]
    one_event[0]["count"] = 1
    assert found(cp.control_plane_pod_restarting, snap(pods=[ready_but_killed], events=one_event)) == []
    many = [pod_event(ready_but_killed, "Killing", "Container etcd failed liveness probe, will be restarted")]
    assert len(found(cp.control_plane_pod_restarting, snap(pods=[ready_but_killed], events=many))) == 1


def test_control_plane_pods_of_a_node_that_is_down_are_the_nodes_areas_business():
    down = [static_pod(c, "cp3", ready=False, ready_since=7200) for c in ("etcd", "kube-apiserver")]
    nodes = [node("cp1"), node("cp3", "Unknown")]
    assert found(cp.control_plane_pod_restarting, snap(pods=down, nodes=nodes)) == []
    [f] = found(cp.control_plane_pod_restarting, snap(pods=down, nodes=[node("cp1"), node("cp3")]))
    assert f.severity == "broken"


def cert_manager_hook(**kw):
    return hook(
        "webhook.cert-manager.io",
        "cert-manager",
        "cert-manager-webhook",
        timeout=30,
        groups=["cert-manager.io", "acme.cert-manager.io"],
        resources=["*/*"],
        **kw,
    )


def test_a_webhook_on_its_own_api_groups_is_not_described_as_everything():
    s = webhook_snap(
        vwc=[config("cert-manager-webhook", [cert_manager_hook()])],
        services=[svc("cert-manager", "cert-manager-webhook", {"app": "webhook"})],
        slices=[eslice("cert-manager", "cert-manager-webhook", [False])],
        nss=namespaces("default", "kube-system", "cert-manager"),
    )
    [f] = found(cp.admission_webhook_unreachable, s)
    text = " ".join([f.title, f.cause, f.next_step, *f.evidence])
    assert f.severity == "broken" and "cert-manager.io" in text and "acme.cert-manager.io" in text
    assert "all resources in cert-manager.io" in text and "of all resources in every" not in text
    assert "extension-apiserver-authentication" not in text and "own namespace" not in text.lower()
    assert "deadlock" not in text.lower() and "delete" not in f.next_step.lower()


def test_resource_names_only_count_in_their_own_group():
    apps_pods = webhook_snap(
        vwc=[config("c", [hook(groups=["apps"], resources=["pods"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, apps_pods)
    assert "deadlock" not in f.cause.lower() and "own namespace" not in f.cause.lower()
    core_pods = webhook_snap(
        vwc=[config("c", [hook(groups=[""], resources=["pods"])])],
        services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
        slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
    )
    [f] = found(cp.admission_webhook_unreachable, core_pods)
    assert "deadlock" in f.cause.lower() and "own namespace" in f.cause.lower()


def test_no_self_deadlock_claim_when_the_webhook_has_an_object_selector_or_match_conditions():
    for extra in (
        {"objectSelector": {"matchLabels": {"policy": "on"}}},
        {"matchConditions": [{"name": "x", "expression": "true"}]},
    ):
        s = webhook_snap(
            vwc=[config("c", [hook(extra=extra)])],
            services=[svc("gatekeeper-system", "gatekeeper-webhook-service", {"a": "b"})],
            slices=[eslice("gatekeeper-system", "gatekeeper-webhook-service", [False])],
        )
        [f] = found(cp.admission_webhook_unreachable, s)
        assert "deadlock" not in f.cause.lower() and "own namespace" not in f.cause.lower()
        assert any("objectSelector" in e or "matchConditions" in e for e in f.evidence)


def test_etcd_at_80_percent_is_not_about_to_go_read_only():
    [f] = found(cp.etcd_space_low, snap(metrics={"etcd_db_used": [vec(0.82)]}))
    assert "about to" not in f.title and "82%" in f.title and "read-only" in f.cause


def test_the_apiservice_command_only_selects_endpointslices_by_the_service_name_label():
    api = apiservice("v1beta1.metrics.k8s.io")
    [f] = found(cp.apiservice_unavailable, snap(apiservices=[api]))
    assert "pods,endpointslices" not in f.command and "kubernetes.io/service-name" in f.command
    assert f.command.split()[3:5] == ["get", "endpointslices"]
    s = snap(apiservices=[api], services=[svc("kube-system", "metrics-server", {"k8s-app": "metrics-server"})])
    [f] = found(cp.apiservice_unavailable, s)
    assert f.command == "kubectl -n kube-system get pods -l k8s-app=metrics-server"


def test_a_count_from_weeks_ago_is_not_an_event_storm_of_the_last_hour():
    old_loop = storm_event("web-0", 1, 20000, span=10 * DAY)
    assert found(cp.event_storm, snap(events=[old_loop])) == []
    # the same count, spread over the last half hour, is one; and the title says it is an estimate for the hour
    [f] = found(cp.event_storm, snap(events=[storm_event("web-0", 1, 4000, span=1800)]))
    assert "4000 in the last hour" in f.title
    [f] = found(cp.event_storm, snap(events=[storm_event("web-0", 1, 20000, span=7200)]))
    assert "about 1000" in f.title and "in the last hour" in f.title


def test_findings_say_whose_they_are_and_what_they_cover():
    etcd = static_pod("etcd", "cp1", restarts=9, waiting="CrashLoopBackOff", finished_ago=30)
    api = static_pod("kube-apiserver", "cp1", restarts=9, waiting="CrashLoopBackOff", finished_ago=30)
    [f] = found(cp.control_plane_pod_restarting, snap(pods=[etcd, api]))
    assert f.covers == {"kube-system/pod/etcd-cp1", "kube-system/pod/kube-apiserver-cp1"} and f.namespaces == []
    assert (
        cp.control_plane_pod_restarting.__name__ in base_checks()
        and base_checks()["control_plane_pod_restarting"].rank == 10
    )
    ns = terminating("team-a", [], ago=3600)
    [f] = found(cp.namespace_stuck_terminating, snap(namespaces=[ns]))
    assert f.namespaces == ["team-a"]
    [f] = found(cp.event_storm, snap(events=[storm_event("web-0", 1, 4000, span=1800)]))
    assert f.namespaces == ["prod"] and f.covers == {"prod/pod/web-0"}


def base_checks():
    from backend.harness.checks import base

    return {c.name: c for c in base._CHECKS.values() if c.fn.__module__ == cp.__name__}


def test_an_apiservice_whose_pods_cannot_pull_follows_from_the_pull_finding():
    """metrics-server's image is refused: one cause. The APIService finding covers the pods behind its Service and
    ranks below the image-pull finding, so the report holds one broken finding that lists the APIService under it."""
    from backend.harness.checks import base

    ms = pod("kube-system", "metrics-server-1", {"k8s-app": "metrics-server"}, ready=False, phase="Pending")
    ms["spec"] = {"containers": [{"name": "c", "image": "registry.corp/ms:1"}]}
    ms["status"]["containerStatuses"] = [
        {
            "name": "c",
            "state": {"waiting": {"reason": "ImagePullBackOff", "message": "unauthorized: authentication required"}},
        }
    ]
    s = snap(
        pods=[ms],
        services=[svc("kube-system", "metrics-server", {"k8s-app": "metrics-server"})],
        apiservices=[apiservice("v1beta1.metrics.k8s.io")],
        serviceaccounts=[],
        events=[],
    )
    [api] = found(cp.apiservice_unavailable, s)
    assert api.covers == {"kube-system/pod/metrics-server-1"} and base_checks()["apiservice_unavailable"].rank == 60
    report = base.run(s, only=["access", "control_plane"])
    assert [f.check for f in report.findings] == ["image_pull_denied"]
    assert [a["check"] for a in report.findings[0].also] == ["apiservice_unavailable"]


# ── a webhook that every node's heartbeat waits for ──────────────────────────


def node_lease(name, age):
    return {"metadata": {"name": name, "namespace": "kube-node-lease"}, "spec": {"renewTime": iso(age)}}


def frozen(hooks, ages=(90, 95, 92), *, age=DAY, server=True, ready=(True,)):
    """A webhook with a ready pod behind it, and nodes whose leases are this old."""
    s = webhook_snap(
        vwc=[config("opa-validating-webhook", hooks, age=age)],
        services=[svc("opa", "opa", {"app": "opa"})],
        slices=[eslice("opa", "opa", list(ready))],
        nss=namespaces("default", "kube-system", "kube-node-lease", "opa"),
    )
    s.objects["leases"] = [node_lease(f"n{i}", a) for i, a in enumerate(ages)]
    s.objects["nodes"] = [{"metadata": {"name": f"n{i}", "creationTimestamp": iso(DAY)}, "status": {"conditions": [
        {"type": "Ready", "status": "True"}]}} for i in range(len(ages))]
    s.server_now = s.now if server else None
    return s


def opa(**kw):
    return hook("validating-webhook.openpolicyagent.org", "opa", "opa", **kw)


def test_outage_jetstack_a_webhook_that_hangs_stops_every_node():
    s = frozen([opa()])
    [f] = found(cp.admission_webhook_not_answering, s)
    assert (f.severity, f.ref) == ("broken", "validatingwebhookconfiguration/opa-validating-webhook")
    assert "not answering" in f.title and "likely" in f.cause and "opa/opa" in f.cause
    assert "delete" in f.next_step and any("3 of 3 nodes" in e for e in f.evidence)
    assert found(cp.admission_webhook_covers_nodes, s) == []  # said once
    from backend.harness.checks import nodes as N

    s.objects["leases"] = [node_lease(f"n{i}", 900) for i in range(3)]
    assert list(N.node_stale_lease(s)) == []  # the webhook explains it: no second, wrong suspect


def test_a_hanging_webhook_is_only_blamed_when_it_can_be_the_cause():
    quiet = [
        frozen([opa()], (5, 6, 4)),  # every node renews
        frozen([opa()], (900, 5, 6)),  # one node is gone: that is the node
        frozen([opa(policy="Ignore")]),
        frozen([opa(operations=("CREATE",))]),
        frozen([opa(resources=("ingresses", "services"))]),
        frozen([opa(ns_selector={"matchExpressions": [
            {"key": "kubernetes.io/metadata.name", "operator": "NotIn", "values": ["kube-node-lease"]}]})]),
        frozen([opa(extra={"objectSelector": {"matchLabels": {"policy": "on"}}})]),
        frozen([opa()], age=30),  # made after the nodes fell silent
        frozen([opa()], server=False),  # this machine's clock may be off by a minute
        frozen([opa()], ready=(False,)),  # nothing behind it: the other check says so
    ]
    for i, s in enumerate(quiet):
        assert found(cp.admission_webhook_not_answering, s) == [], i
    scoped = opa()
    scoped["rules"][0]["scope"] = "Cluster"
    assert found(cp.admission_webhook_not_answering, frozen([scoped])) == []
    assert len(found(cp.admission_webhook_not_answering, frozen([opa()], (400, 410, 420), server=False))) == 1


def test_a_webhook_every_node_waits_for_is_a_risk_while_all_is_well():
    [f] = found(cp.admission_webhook_covers_nodes, frozen([opa()], (5, 6, 4)))
    assert f.severity == "at_risk" and "every node" in f.title and "kube-node-lease" in f.next_step
    assert found(cp.admission_webhook_covers_nodes, frozen([opa(resources=("ingresses",))], (5, 6, 4))) == []


def test_nodes_that_stopped_one_by_one_are_not_a_hanging_webhook():
    day = 86400
    assert found(cp.admission_webhook_not_answering, frozen([opa()], (3 * day, day, 600))) == []
    assert found(cp.admission_webhook_not_answering, frozen([opa()], (600,))) == []  # one node: it may just be off
    [f] = found(cp.admission_webhook_not_answering, frozen([opa()], (3 * day, 100, 95)))  # one was already gone
    assert any("2 of 3 nodes" in e for e in f.evidence)


def test_when_two_webhooks_could_be_the_hanging_one_neither_is_to_be_deleted():
    s = frozen([opa()])
    s.objects["mutatingwebhookconfigurations"] = [config("injector", [hook("mutate.inject.io", "opa", "opa")])]
    [f] = found(cp.admission_webhook_not_answering, s)
    both = f.title + f.cause + f.next_step
    assert "opa-validating-webhook" in both and "injector" in both
    assert "delete validatingwebhookconfiguration" not in f.next_step and "one at a time" not in f.cause
    assert "which one" in f.next_step

