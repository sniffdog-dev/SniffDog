"""Networking checks (backend/harness/checks/network.py): Services, Ingress and Gateway, the pod network, conntrack."""

import datetime as dt

from backend.harness.checks import base, network
from backend.harness.checks.base import Snapshot

NOW = base.ts("2026-12-18T12:00:00Z")
DAY = 86400


def iso(ago: float = 0) -> str:
    return dt.datetime.fromtimestamp(NOW - ago, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mine(snap: Snapshot) -> list:
    """Every check in network.py over one snapshot, the way the runner does it (without importing other areas)."""
    out = []
    for c in base._CHECKS.values():
        if c.fn.__module__ == network.__name__ and not [n for n in c.needs if n not in snap.objects]:
            try:
                out += list(c.fn(snap))
            except base.NotChecked:
                pass
    return base._fold(out)  # as the runner does: what follows from a root cause is listed under it


def by(found, check):
    return [f for f in found if f.check == check]


def checks(found):
    return sorted(f.check for f in found)


# ── builders ─────────────────────────────────────────────────────────────────


def pod(
    n,
    labels=None,
    *,
    ns="shop",
    ready=True,
    phase="Running",
    ports=((8080, "http"),),
    age=DAY,
    node="node-1",
    waiting=None,
    last=None,
    restarts=0,
    probe_port=None,
    ready_since=None,
    hostnet=False,
    deleting=False,
    owner="web-6d9f",
    sidecars=(),
):
    cports = [({"containerPort": p, "name": nm} if nm else {"containerPort": p}) for p, nm in ports]
    app = {"name": "app", "image": "shop/web:1.4", "ports": cports}
    if probe_port:
        app["readinessProbe"] = {"httpGet": {"path": "/ready", "port": probe_port}}
    state = {"waiting": waiting} if waiting else {"running": {"startedAt": iso(600)}}
    o = {
        "metadata": {
            "name": n,
            "namespace": ns,
            "creationTimestamp": iso(age),
            "labels": labels if labels is not None else {"app": "web"},
            "ownerReferences": [{"kind": "ReplicaSet", "name": owner}],
        },
        "spec": {"nodeName": node, "containers": [app, *sidecars], **({"hostNetwork": True} if hostnet else {})},
        "status": {
            "phase": phase,
            "conditions": [
                {
                    "type": "Ready",
                    "status": "True" if ready else "False",
                    "lastTransitionTime": iso(ready_since if ready_since is not None else age),
                }
            ],
            "containerStatuses": [
                {"name": "app", "ready": ready, "restartCount": restarts, "state": state, "lastState": last or {}}
            ],
        },
    }
    if deleting:
        o["metadata"]["deletionTimestamp"] = iso(10)
    return o


def svc(
    n="web", *, ns="shop", selector=None, ports=None, type="ClusterIP", age=DAY, cluster_ip="10.96.1.5", **spec_extra
):
    s = {
        "clusterIP": cluster_ip,
        "type": type,
        "ports": ports if ports is not None else [{"port": 80, "targetPort": 8080}],
    }
    if selector is not False:
        s["selector"] = selector if selector is not None else {"app": "web"}
    s.update(spec_extra)
    return {
        "metadata": {"name": n, "namespace": ns, "creationTimestamp": iso(age)},
        "spec": s,
        "status": {"loadBalancer": {}},
    }


def workload(kind="Deployment", n="web", *, ns="shop", labels=None, replicas=2):
    return {
        "metadata": {"name": n, "namespace": ns, "creationTimestamp": iso(DAY)},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": labels or {"app": "web"}},
            "template": {"metadata": {"labels": labels or {"app": "web"}}, "spec": {"containers": []}},
        },
    }


def event(kind, n, reason, message, *, ns="shop", ago=120, type="Warning"):
    return {
        "involvedObject": {"kind": kind, "name": n, "namespace": ns},
        "reason": reason,
        "message": message,
        "type": type,
        "lastTimestamp": iso(ago),
        "count": 5,
    }


def ingress(
    n="web",
    *,
    ns="shop",
    service="web",
    port=80,
    host="shop.example.com",
    cls="nginx",
    age=DAY,
    annotations=None,
    path="/",
):
    backend = {"service": {"name": service, "port": ({"name": port} if isinstance(port, str) else {"number": port})}}
    spec = {"rules": [{"host": host, "http": {"paths": [{"path": path, "pathType": "Prefix", "backend": backend}]}}]}
    if cls:
        spec["ingressClassName"] = cls
    return {
        "metadata": {"name": n, "namespace": ns, "creationTimestamp": iso(age), "annotations": annotations or {}},
        "spec": spec,
    }


def node(n, *, ready="True", age=DAY * 30, extra=None, memory="16Gi"):
    conds = [{"type": "Ready", "status": ready}] + (extra or [])
    return {
        "metadata": {"name": n, "creationTimestamp": iso(age)},
        "status": {"conditions": conds, "capacity": {"memory": memory}},
    }


def daemonset(n, *, ns="kube-system", desired=3, ready_n=3):
    return {
        "metadata": {"name": n, "namespace": ns, "creationTimestamp": iso(DAY * 30)},
        "status": {"desiredNumberScheduled": desired, "numberReady": ready_n, "updatedNumberScheduled": desired},
    }


def ds_pod(
    ds, node_name, *, ns="kube-system", ready=True, age=DAY, ready_since=None, waiting=None, restarts=0, last=None
):
    p = pod(
        f"{ds}-{node_name}",
        {"k8s-app": ds},
        ns=ns,
        ready=ready,
        age=age,
        node=node_name,
        owner=ds,
        ready_since=ready_since,
        waiting=waiting,
        restarts=restarts,
        last=last,
    )
    p["metadata"]["ownerReferences"] = [{"kind": "DaemonSet", "name": ds}]
    return p


def healthy(**over) -> Snapshot:
    """A small shop: 3 nodes, a web Deployment (2 ready pods) behind a Service and an Ingress, the CNI and proxy."""
    objs = {
        "pods": [
            pod("web-6d9f-aaaaa", node="node-1"),
            pod("web-6d9f-bbbbb", node="node-2"),
            *[ds_pod("aws-node", f"node-{i}") for i in (1, 2, 3)],
            *[ds_pod("kube-proxy", f"node-{i}") for i in (1, 2, 3)],
        ],
        "services": [svc()],
        "deployments": [workload()],
        "statefulsets": [],
        "daemonsets": [daemonset("aws-node"), daemonset("kube-proxy")],
        "replicasets": [],
        "jobs": [],
        "cronjobs": [],
        "ingresses": [ingress()],
        "ingressclasses": [{"metadata": {"name": "nginx"}, "spec": {"controller": "k8s.io/ingress-nginx"}}],
        "networkpolicies": [],
        "events": [],
        "nodes": [node(f"node-{i}") for i in (1, 2, 3)],
        "gateways": [],
        "httproutes": [],
        "endpointslices": [],
    }
    objs.update(over.pop("objects", {}))
    return Snapshot(objects=objs, now=NOW, **over)


def metric(value, **labels):
    return [{"metric": labels, "value": [NOW, str(value)]}]


# ── healthy look-alikes ──────────────────────────────────────────────────────


def test_a_healthy_cluster_is_silent():
    assert mine(healthy()) == []


def test_services_that_are_normal_stay_silent():
    odd = [
        svc("db", selector={"app": "db"}, cluster_ip="None"),  # headless, selects nothing now
        svc("ext", selector=False, cluster_ip="None"),  # no selector at all
        svc("cdn", selector=False, type="ExternalName", ports=[], externalName="cdn.example.com", cluster_ip=""),
        svc("manual", selector=False),  # endpoints managed by hand
        svc("fresh", selector={"app": "new"}, age=60),
    ]  # created a minute ago
    assert mine(healthy(objects={"services": [svc(), *odd]})) == []


def test_missing_and_null_fields_never_crash_or_accuse():
    junk = [{}, {"metadata": None, "spec": None, "status": None}, {"metadata": {"name": "x"}}]
    snap = Snapshot(
        now=NOW,
        objects={
            k: list(junk)
            for k in (
                "pods",
                "services",
                "deployments",
                "statefulsets",
                "daemonsets",
                "replicasets",
                "jobs",
                "cronjobs",
                "ingresses",
                "ingressclasses",
                "networkpolicies",
                "events",
                "nodes",
                "gateways",
                "httproutes",
                "endpointslices",
            )
        },
    )
    assert mine(snap) == []
    assert (
        mine(
            Snapshot(now=NOW, objects={k: [] for k in snap.objects}, metrics={"node_conntrack": [{}, {"value": None}]})
        )
        == []
    )


# ── Services whose selector matches no pods, and Services whose pods are all unready ──


def test_a_selector_typo_is_a_service_without_pods_and_names_the_nearest_labels():
    snap = healthy(objects={"services": [svc(selector={"app": "web-api"})], "ingresses": [ingress()]})
    (f,) = mine(snap)
    assert f.check == "service_selects_no_pods" and f.severity == "broken" and f.ref == "shop/service/web"
    assert "app=web-api" in " ".join(f.evidence) and "app=web" in " ".join(f.evidence) and "label" in f.cause
    assert "selects no pods" in f.title and f.command.startswith("kubectl ")


def test_a_service_owned_by_an_operator_is_left_alone():
    owned = svc(selector={"app": "ghost"})
    owned["metadata"]["ownerReferences"] = [{"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout", "name": "web"}]
    assert mine(healthy(objects={"services": [svc(), owned]})) == []


def test_a_service_without_pods_that_nothing_uses_is_at_risk_not_broken():
    (f,) = mine(healthy(objects={"services": [svc(selector={"app": "ghost"})], "ingresses": []}))
    assert f.severity == "at_risk"


def test_scaled_to_zero_or_not_yet_scheduled_is_not_a_selector_problem():
    snap = healthy(objects={"pods": [], "deployments": [workload(replicas=0)]})
    assert mine(snap) == []
    snap = healthy(
        objects={"pods": [], "deployments": [workload(replicas=3)]}
    )  # no pods yet: rollouts' story, not ours
    assert mine(snap) == []
    sts = healthy(objects={"pods": [], "deployments": [], "statefulsets": [workload("StatefulSet", replicas=0)]})
    assert mine(sts) == []


def test_outage_monzo_a_service_scaled_to_zero_is_normal_to_the_api_and_the_failure_was_in_linkerd():
    """Monzo (27 Oct 2017): a Service whose Deployment was scaled to 0 had no endpoints, and the service-discovery proxy
    (linkerd) crashed parsing that empty answer, which took payments down. The cluster API shows only the empty Service
    and the zero-replica Deployment: exactly what scaled-to-zero workloads always look like. The failure was in a
    client of the API, which Kubernetes does not record, so no check may call this broken."""
    snap = healthy(objects={"pods": [], "deployments": [workload(replicas=0)]})
    assert by(mine(snap), "service_selects_no_pods") == [] and by(mine(snap), "service_pods_not_ready") == []


def test_all_pods_unready_is_a_different_finding_from_no_pods():
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off 5m0s restarting failed container=app"}
    last = {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": iso(60)}}
    pods = [pod(f"web-6d9f-{s}", ready=False, restarts=12, waiting=waiting, last=last) for s in ("aaaaa", "bbbbb")]
    (f,) = mine(healthy(objects={"pods": pods}))
    assert f.check == "service_pods_not_ready" and f.severity == "broken" and f.ref == "shop/service/web"
    assert "no ready pods" in f.title and "CrashLoopBackOff" in f.title and "2" in f.title
    assert "exist" in f.cause


def test_a_probe_that_fails_is_named_from_the_event():
    pods = [pod("web-6d9f-aaaaa", ready=False, ready_since=1800)]
    ev = event(
        "Pod",
        "web-6d9f-aaaaa",
        "Unhealthy",
        'Readiness probe failed: Get "http://10.0.1.5:8080/ready": connection refused',
    )
    (f,) = mine(healthy(objects={"pods": pods, "events": [ev]}))
    assert (
        f.check == "service_pods_not_ready"
        and "readiness probe" in f.cause.lower()
        and "connection refused" in " ".join(f.evidence)
    )


def test_some_ready_pods_a_rollout_and_young_pods_are_not_findings():
    one_bad = [pod("web-6d9f-aaaaa"), pod("web-6d9f-bbbbb", ready=False, ready_since=3600)]
    assert mine(healthy(objects={"pods": one_bad})) == []
    young = [pod("web-6d9f-aaaaa", ready=False, age=90), pod("web-6d9f-bbbbb", ready=False, age=90)]
    assert mine(healthy(objects={"pods": young})) == []
    just_flipped = [pod("web-6d9f-aaaaa", ready=False, ready_since=40)]
    assert mine(healthy(objects={"pods": just_flipped})) == []
    done = [pod("web-6d9f-aaaaa", ready=False, phase="Succeeded")]
    assert mine(healthy(objects={"pods": done, "deployments": [workload(replicas=0)]})) == []
    published = healthy(
        objects={
            "pods": [pod("web-6d9f-aaaaa", ready=False, ready_since=3600)],
            "services": [svc(publishNotReadyAddresses=True)],
        }
    )
    assert mine(published) == []


def test_outage_ravelin_pods_shutting_down_leave_no_trace_in_the_api_and_must_not_alarm():
    """Ravelin (Jul 2019): during a rollout the ingress kept sending requests to pods that had already got SIGTERM, so
    clients saw 502s. Seen from the API, a pod being replaced is just a pod with a deletionTimestamp next to ready ones,
    and the Ingress is healthy; the race between endpoint removal and SIGTERM leaves no object that records it. So the
    only honest test is that a rollout in progress, and a Service whose last old pod is terminating, are silent."""
    rolling = [
        pod("web-6d9f-aaaaa", ready=False, deleting=True),
        pod("web-7c8d-bbbbb"),
        pod("web-7c8d-ccccc", ready=False, age=40),
    ]
    assert mine(healthy(objects={"pods": rolling})) == []
    last_old = [pod("web-6d9f-aaaaa", ready=False, deleting=True)]
    assert mine(healthy(objects={"pods": last_old})) == []


def test_services_sharing_the_same_unready_pods_are_one_finding():
    waiting = {"reason": "ImagePullBackOff", "message": "Back-off pulling image shop/web:1.5"}
    pods = [pod("web-6d9f-aaaaa", ready=False, waiting=waiting, ready_since=3600)]
    found = mine(healthy(objects={"pods": pods, "services": [svc(), svc("web-metrics", ports=[{"port": 9090}])]}))
    assert len(found) == 1 and "ImagePullBackOff" in found[0].title and "web-metrics" in " ".join(found[0].evidence)


def test_the_dns_service_is_left_to_the_dns_checks():
    sel = {"k8s-app": "kube-dns"}
    dns = svc("kube-dns", ns="kube-system", selector=sel)
    assert mine(healthy(objects={"services": [svc(), dns]})) == []


# ── ports ────────────────────────────────────────────────────────────────────


def test_a_named_target_port_that_no_pod_declares_is_broken():
    snap = healthy(objects={"services": [svc(ports=[{"name": "web", "port": 80, "targetPort": "http-web"}])]})
    (f,) = mine(snap)
    assert f.check == "service_target_port_unmatched" and f.severity == "broken"
    assert "http-web" in f.title and "http" in " ".join(f.evidence)


def test_a_named_target_port_that_matches_or_matches_some_pods_is_fine():
    assert mine(healthy(objects={"services": [svc(ports=[{"port": 80, "targetPort": "http"}])]})) == []
    mixed = [pod("web-6d9f-aaaaa"), pod("web-7c8d-bbbbb", ports=((8080, "http-web"),))]
    assert (
        mine(healthy(objects={"pods": mixed, "services": [svc(ports=[{"port": 80, "targetPort": "http-web"}])]})) == []
    )


def test_a_numeric_target_port_is_only_reported_when_the_evidence_is_strong():
    wrong = healthy(objects={"services": [svc(ports=[{"port": 80, "targetPort": 80}])]})
    (f,) = mine(wrong)
    assert f.check == "service_target_port_unmatched" and f.severity == "at_risk" and "likely" in f.cause
    assert "8080" in " ".join(f.evidence)
    omitted = healthy(objects={"services": [svc(ports=[{"port": 80}])]})  # targetPort defaults to 80
    assert checks(mine(omitted)) == ["service_target_port_unmatched"]


def test_numeric_target_port_lookalikes_that_must_stay_silent():
    def with_pods(ports, **kw):
        return healthy(
            objects={
                "pods": [pod("web-6d9f-aaaaa", ports=ports, **kw), pod("web-6d9f-bbbbb", ports=ports, **kw)],
                "services": [svc(ports=[{"port": 80, "targetPort": 80}])],
            }
        )

    assert mine(with_pods(())) == []  # containerPort is optional: nothing declared proves nothing
    assert mine(with_pods(((8080, "http"), (80, "")))) == []  # the port is declared
    assert mine(with_pods(((8080, "http"), (9090, "metrics")))) == []  # several ports declared: the app may use more
    assert mine(with_pods(((8080, "http"),), probe_port=80)) == []  # a probe talks to port 80: something listens
    metrics = healthy(
        objects={"services": [svc(), svc("web-metrics", ports=[{"name": "metrics", "port": 9102, "targetPort": 9102}])]}
    )
    assert mine(metrics) == []
    two_ports = healthy(
        objects={"services": [svc(ports=[{"port": 80, "targetPort": 8080}, {"port": 443, "targetPort": 8443}])]}
    )
    assert mine(two_ports) == []  # one more port than we can prove about
    unready = with_pods(((8080, "http"),), ready=False, ready_since=3600)
    assert by(mine(unready), "service_target_port_unmatched") == []


# ── Ingress and Gateway API ──────────────────────────────────────────────────


def test_an_ingress_backend_naming_a_missing_service_is_broken_and_grouped():
    ings = [
        ingress("shop", service="web-v2"),
        ingress("admin", service="web-v2", host="admin.example.com"),
        ingress("api"),
    ]
    (f,) = mine(healthy(objects={"ingresses": ings}))
    assert (
        f.check == "ingress_backend_missing"
        and f.severity == "broken"
        and "web-v2" in f.title
        and "2 Ingresses" in f.title
    )
    assert "admin.example.com" in " ".join(f.evidence)


def test_an_ingress_backend_port_the_service_does_not_have():
    (f,) = mine(healthy(objects={"ingresses": [ingress(port=8080)]}))
    assert f.check == "ingress_backend_missing" and "port 8080" in f.title and "80" in " ".join(f.evidence)
    named = svc(ports=[{"name": "http", "port": 80, "targetPort": 8080}])
    assert mine(healthy(objects={"services": [named], "ingresses": [ingress(port="http")]})) == []
    (f,) = mine(healthy(objects={"services": [named], "ingresses": [ingress(port="https")]}))
    assert "https" in f.title


def test_ingress_backends_that_are_fine_or_not_ours_to_judge():
    alb = ingress(
        "alb",
        service="ssl-redirect",
        port="use-annotation",
        annotations={"alb.ingress.kubernetes.io/actions.ssl-redirect": '{"Type": "redirect"}'},
    )
    resource = ingress("bucket")
    resource["spec"]["rules"][0]["http"]["paths"][0]["backend"] = {
        "resource": {"apiGroup": "k8s.example.com", "kind": "Bucket", "name": "b"}
    }
    external = ingress("ext", service="cdn", port=443)
    cdn = svc("cdn", selector=False, type="ExternalName", ports=[], externalName="cdn.example.com", cluster_ip="")
    fresh = ingress("fresh", service="not-yet", age=60)
    default_ok = ingress("default")
    default_ok["spec"] = {
        "ingressClassName": "nginx",
        "defaultBackend": {"service": {"name": "web", "port": {"number": 80}}},
    }
    snap = healthy(objects={"ingresses": [alb, resource, external, fresh, default_ok], "services": [svc(), cdn]})
    assert mine(snap) == []


def test_an_ingress_class_that_does_not_exist_is_broken():
    (f,) = mine(healthy(objects={"ingresses": [ingress(cls="traefik"), ingress("b", cls="traefik")]}))
    assert (
        f.check == "ingress_class_missing"
        and f.severity == "broken"
        and "traefik" in f.title
        and "nginx" in " ".join(f.evidence)
    )


def test_ingress_class_lookalikes_stay_silent():
    legacy = ingress(cls=None, annotations={"kubernetes.io/ingress.class": "nginx"})
    both = ingress("both", cls="traefik", annotations={"kubernetes.io/ingress.class": "traefik"})
    unset = ingress("unset", cls=None)
    gce = ingress("gce", cls="gce")
    snap = healthy(objects={"ingresses": [legacy, both, unset, gce], "ingressclasses": []})
    assert mine(snap) == []


def gateway(
    n="edge",
    *,
    ns="infra",
    accepted="True",
    programmed="True",
    reason="Accepted",
    message="",
    generation=3,
    observed=3,
    listeners=None,
    age=DAY,
):
    return {
        "metadata": {"name": n, "namespace": ns, "generation": generation, "creationTimestamp": iso(age)},
        "spec": {"gatewayClassName": "istio"},
        "status": {
            "conditions": [
                {
                    "type": "Accepted",
                    "status": accepted,
                    "reason": reason,
                    "message": message,
                    "observedGeneration": observed,
                },
                {
                    "type": "Programmed",
                    "status": programmed,
                    "reason": "Programmed" if programmed == "True" else "AddressNotAssigned",
                    "message": "no address" if programmed != "True" else "",
                    "observedGeneration": observed,
                },
            ],
            "listeners": listeners or [],
        },
    }


def route(
    n="web",
    *,
    ns="shop",
    parent="edge",
    parent_ns="infra",
    accepted="True",
    resolved="True",
    reason="Accepted",
    resolved_reason="ResolvedRefs",
    message="",
    generation=1,
    observed=1,
):
    return {
        "metadata": {"name": n, "namespace": ns, "generation": generation, "creationTimestamp": iso(DAY)},
        "spec": {"parentRefs": [{"name": parent, "namespace": parent_ns}]},
        "status": {
            "parents": [
                {
                    "parentRef": {"name": parent, "namespace": parent_ns},
                    "controllerName": "istio.io/gateway-controller",
                    "conditions": [
                        {
                            "type": "Accepted",
                            "status": accepted,
                            "reason": reason,
                            "message": message,
                            "observedGeneration": observed,
                        },
                        {
                            "type": "ResolvedRefs",
                            "status": resolved,
                            "reason": resolved_reason,
                            "message": message if resolved != "True" else "",
                            "observedGeneration": observed,
                        },
                    ],
                }
            ]
        },
    }


def test_a_gateway_that_is_not_accepted_or_programmed():
    gw = gateway(accepted="False", reason="InvalidParameters", message="gatewayClassName istio: no such class")
    (f,) = mine(healthy(objects={"gateways": [gw]}))
    assert (
        f.check == "gateway_not_accepted"
        and f.severity == "broken"
        and "infra/edge" in f.title
        and "InvalidParameters" in " ".join(f.evidence)
    )
    (g,) = mine(healthy(objects={"gateways": [gateway(programmed="False")]}))
    assert "AddressNotAssigned" in " ".join(g.evidence) and g.severity == "notice"  # as loadbalancer_pending says it
    other = gateway(programmed="False")
    other["status"]["conditions"][1]["reason"] = "Invalid"
    (h,) = mine(healthy(objects={"gateways": [other]}))
    assert h.severity == "broken" and "not programmed" in h.title


def test_a_gateway_listener_that_cannot_resolve_its_certificate():
    listener = {
        "name": "https",
        "conditions": [
            {
                "type": "ResolvedRefs",
                "status": "False",
                "reason": "InvalidCertificateRef",
                "message": "secret infra/edge-tls not found",
            }
        ],
    }
    (f,) = mine(healthy(objects={"gateways": [gateway(listeners=[listener])]}))
    assert "https" in " ".join(f.evidence) and "InvalidCertificateRef" in " ".join(f.evidence)


def test_healthy_stale_young_and_unreported_gateways_are_silent():
    stale = gateway(accepted="False", generation=4, observed=3)  # the controller has not seen the latest spec yet
    unreported = {"metadata": {"name": "bare", "namespace": "infra", "creationTimestamp": iso(DAY)}, "spec": {}}
    young = gateway(accepted="False", age=60)
    assert mine(healthy(objects={"gateways": [gateway(), stale, unreported, young, None or {}]})) == []


def test_httproutes_not_accepted_are_grouped_by_gateway_and_reason():
    routes = [
        route(f"r{i}", accepted="False", reason="NotAllowedByListeners", message="no listener allows namespace shop")
        for i in range(3)
    ] + [route("ok")]
    (f,) = mine(healthy(objects={"gateways": [gateway()], "httproutes": routes}))
    assert f.check == "httproute_not_accepted" and f.severity == "broken" and "3 HTTPRoutes" in f.title
    assert "NotAllowedByListeners" in f.title and f.affects == 3
    (g,) = mine(
        healthy(
            objects={
                "gateways": [gateway()],
                "httproutes": [
                    route(resolved="False", resolved_reason="BackendNotFound", message='Service "web" not found')
                ],
            }
        )
    )
    assert "BackendNotFound" in " ".join(g.evidence) and "shop/web" in g.title


def test_a_route_of_a_gateway_that_is_itself_broken_is_not_a_second_finding():
    gw = gateway(accepted="False", reason="InvalidParameters")
    r = route(accepted="False", reason="NoMatchingParent")
    assert checks(mine(healthy(objects={"gateways": [gw], "httproutes": [r]}))) == ["gateway_not_accepted"]
    assert (
        mine(
            healthy(
                objects={"gateways": [gateway()], "httproutes": [route(generation=2, observed=1, accepted="False")]}
            )
        )
        == []
    )


# ── the pod network: CNI and kube-proxy, sandboxes, conntrack, NodeNetworkUnavailable ──


def test_cni_pods_not_ready_on_some_nodes():
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off 5m0s restarting failed container=aws-node"}
    pods = [
        ds_pod("aws-node", "node-1"),
        ds_pod("aws-node", "node-2", ready=False, ready_since=3600, waiting=waiting, restarts=9),
        ds_pod("aws-node", "node-3"),
        pod("web-6d9f-aaaaa", node="node-2"),
        pod("web-6d9f-bbbbb", node="node-1"),
    ]
    snap = healthy(
        objects={"pods": pods, "daemonsets": [daemonset("aws-node", desired=3, ready_n=2), daemonset("kube-proxy")]}
    )
    (f,) = mine(snap)
    assert (
        f.check == "network_daemonset_not_ready"
        and f.severity == "at_risk"
        and "aws-node" in f.title
        and "1 of 3" in f.title
    )
    assert "node-2" in " ".join(f.evidence) and f.affects == 1 and "CrashLoopBackOff" in " ".join(f.evidence)


def test_kube_proxy_down_on_all_nodes_is_broken():
    pods = [ds_pod("kube-proxy", f"node-{i}", ready=False, ready_since=3600) for i in (1, 2, 3)]
    (f,) = mine(
        healthy(objects={"pods": pods, "daemonsets": [daemonset("kube-proxy", ready_n=0), daemonset("aws-node")]})
    )
    assert f.severity == "broken" and "kube-proxy" in f.title and "all 3" in f.title


def test_daemonsets_that_are_fine_or_not_the_pod_network_stay_silent():
    young = [
        ds_pod("aws-node", "node-1", ready=False, age=90),
        ds_pod("aws-node", "node-2"),
        ds_pod("aws-node", "node-3"),
    ]
    assert mine(healthy(objects={"pods": young, "daemonsets": [daemonset("aws-node", ready_n=2)]})) == []
    dead_node = [node("node-1"), node("node-2", ready="Unknown"), node("node-3")]
    pods = [
        ds_pod("aws-node", "node-1"),
        ds_pod("aws-node", "node-2", ready=False, ready_since=3600),
        ds_pod("aws-node", "node-3"),
    ]
    assert (
        mine(healthy(objects={"pods": pods, "nodes": dead_node, "daemonsets": [daemonset("aws-node", ready_n=2)]}))
        == []
    )
    mine_ = [ds_pod("log-agent", "node-1", ready=False, ready_since=3600)]
    assert mine(healthy(objects={"pods": mine_, "daemonsets": [daemonset("log-agent", ready_n=0)]})) == []
    assert (
        mine(healthy(objects={"daemonsets": [daemonset("aws-node", desired=0, ready_n=0)], "pods": []})) == []
    )  # kube-proxy replaced by the CNI: nothing to say


IP = (
    "Failed to create pod sandbox: rpc error: code = Unknown desc = failed to set up sandbox container "
    '"9f2c" network for pod "web-6d9f-ccccc": networkPlugin cni failed to set up pod "web-6d9f-ccccc_shop" '
    "network: add cmd: failed to assign an IP address to container"
)


def stuck(n, *, node_name="node-2", age=1800, ns="shop"):
    p = pod(n, ready=False, phase="Pending", age=age, node=node_name, waiting={"reason": "ContainerCreating"}, ns=ns)
    p["status"]["conditions"] = [{"type": "PodScheduled", "status": "True"}, {"type": "Ready", "status": "False"}]
    return p


def test_pods_stuck_in_containercreating_because_no_ip_could_be_assigned():
    pods = [stuck(f"web-6d9f-{s}") for s in ("ccccc", "ddddd", "eeeee")]
    evs = [event("Pod", p["metadata"]["name"], "FailedCreatePodSandBox", IP, ago=30) for p in pods]
    (f,) = mine(healthy(objects={"pods": pods, "events": evs}))
    assert f.check == "pods_stuck_creating_sandbox" and f.severity == "broken" and f.affects == 3
    assert "3 pods" in f.title and "IP address" in f.title and "node-2" in " ".join(f.evidence)
    assert "subnet" in f.next_step or "IP" in f.next_step


def test_a_cni_that_is_not_ready_on_the_node_is_a_different_cause_from_no_ips():
    a, b = stuck("web-6d9f-ccccc"), stuck("job-1", node_name="node-3")
    evs = [
        event("Pod", "web-6d9f-ccccc", "FailedCreatePodSandBox", IP, ago=30),
        event(
            "Pod", "job-1", "FailedCreatePodSandBox", "network plugin is not ready: cni config uninitialized", ago=20
        ),
    ]
    found = mine(healthy(objects={"pods": [a, b], "events": evs}))
    found = by(
        found, "pods_stuck_creating_sandbox"
    )  # (two causes behind one Service: its finding stays, partly explained)
    assert len(found) == 2
    assert sum("IP address" in f.title for f in found) == 1 and sum("CNI" in f.title for f in found) == 1


def test_sandbox_failures_that_healed_or_are_young_are_not_findings():
    ok = pod("web-6d9f-ccccc")  # Running now: the sandbox was created on a retry
    young = stuck("web-6d9f-ddddd", age=60)
    old_event = event("Pod", "web-6d9f-eeeee", "FailedCreatePodSandBox", IP, ago=7200)
    gone = stuck("web-6d9f-eeeee")
    evs = [
        event("Pod", "web-6d9f-ccccc", "FailedCreatePodSandBox", IP, ago=900),
        event("Pod", "web-6d9f-ddddd", "FailedCreatePodSandBox", IP, ago=20),
        old_event,
    ]
    assert mine(healthy(objects={"pods": [ok, young, gone], "events": evs})) == []
    no_event = stuck("web-6d9f-fffff")  # ContainerCreating for other reasons (a slow volume): not the network's finding
    assert by(mine(healthy(objects={"pods": [no_event]})), "pods_stuck_creating_sandbox") == []


def test_outage_loveholidays_conntrack_table_full_on_small_nodes():
    """loveholidays: halving the nodes' RAM halved nf_conntrack_max, and an aggregation service doing 10,000+ requests a
    second filled the table, so connections were reset. node_exporter's conntrack metrics show it in Prometheus, and the
    node object shows the memory the limit follows; the API server alone shows nothing, so without metrics there is no
    finding."""
    nodes = [node("gke-agg-1", memory="7Gi"), node("gke-web-1", memory="16Gi"), node("node-3")]
    m = {
        "node_conntrack": [
            {"metric": {"node": "gke-agg-1", "instance": "10.0.1.7:9100"}, "value": [NOW, "0.97"]},
            {"metric": {"node": "gke-web-1"}, "value": [NOW, "0.31"]},
        ]
    }
    (f,) = mine(healthy(objects={"nodes": nodes}, metrics=m))
    assert f.check == "conntrack_near_full" and f.severity == "broken" and "gke-agg-1" in f.title and "97%" in f.title
    assert "7Gi" in " ".join(f.evidence) and "gke-web-1" not in f.title
    assert mine(healthy(objects={"nodes": nodes})) == []


def test_conntrack_at_80_percent_is_at_risk_and_below_it_is_fine():
    (f,) = mine(
        healthy(
            metrics={
                "node_conntrack": [
                    {"metric": {"node": "node-1"}, "value": [NOW, "0.84"]},
                    {"metric": {"node": "node-2"}, "value": [NOW, "0.85"]},
                ]
            }
        )
    )
    assert f.severity == "at_risk" and "2 nodes" in f.title
    assert mine(healthy(metrics={"node_conntrack": metric(0.5, node="node-1")})) == []


def test_outage_mindtickle_and_prezi_snat_on_eks_is_a_setting_not_a_failure_the_api_can_show():
    """MindTickle (A006, pod-to-NLB calls in another VPC failing) and Prezi (A018, 1 and 3 second connect delays from
    the SNAT/conntrack race): the fix for both was AWS_VPC_K8S_CNI_EXTERNALSNAT=true on the aws-node DaemonSet. That
    variable is visible in the API, but its absence is the default on every healthy EKS cluster, and whether it hurts
    depends on the VPC layout and on traffic that no object records (they found it with packet captures and traces).
    Flagging it would be a lint that fires on most EKS clusters, so nothing is flagged: this pins that a healthy
    aws-node DaemonSet is silent."""
    ds = daemonset("aws-node")
    ds["spec"] = {
        "template": {
            "spec": {
                "containers": [
                    {
                        "name": "aws-node",
                        "env": [
                            {"name": "AWS_VPC_K8S_CNI_CUSTOM_NETWORK_CFG", "value": "false"},
                            {"name": "WARM_ENI_TARGET", "value": "1"},
                        ],
                    }
                ]
            }
        }
    }
    assert mine(healthy(objects={"daemonsets": [ds, daemonset("kube-proxy")]})) == []


def test_nodes_with_networkunavailable_are_broken_once_they_have_had_time():
    cond = {
        "type": "NetworkUnavailable",
        "status": "True",
        "reason": "NoRouteCreated",
        "message": "RouteController failed to create a route",
    }
    nodes = [
        node("node-1", extra=[cond]),
        node("node-2", extra=[cond]),
        node("node-3"),
        node("node-4", extra=[cond], age=60),
        node("node-5", extra=[{"type": "NetworkUnavailable", "status": "False", "reason": "CalicoIsUp"}]),
    ]
    (f,) = mine(healthy(objects={"nodes": nodes}))
    assert (
        f.check == "node_network_unavailable"
        and f.severity == "broken"
        and "2 nodes" in f.title
        and "NoRouteCreated" in f.title
    )
    assert "node-4" not in " ".join(f.evidence)


# ── NetworkPolicy ────────────────────────────────────────────────────────────


def netpol(n="default-deny", *, ns="shop", selector=None, types=("Ingress",), ingress=None, egress=None):
    s = {"podSelector": {} if selector is None else selector}
    if types is not None:
        s["policyTypes"] = list(types)
    if ingress is not None:
        s["ingress"] = ingress
    if egress is not None:
        s["egress"] = egress
    return {"metadata": {"name": n, "namespace": ns}, "spec": s}


CALICO = [daemonset("calico-node")]


def test_a_deny_all_ingress_policy_blocks_the_pods_behind_a_service():
    ds = [daemonset("calico-node"), daemonset("kube-proxy")]
    (f,) = mine(healthy(objects={"networkpolicies": [netpol()], "daemonsets": ds}))
    assert (
        f.check == "networkpolicy_blocks_service"
        and f.severity == "at_risk"
        and "shop/web" in f.title
        and "default-deny" in f.title
    )
    assert "ingress" in f.cause.lower() and "likely" in f.cause
    weave = [daemonset("weave-net")]
    (g,) = mine(healthy(objects={"networkpolicies": [netpol()], "daemonsets": weave}))
    assert g.severity == "at_risk"


def test_networkpolicies_that_allow_something_or_do_not_apply_are_silent():
    allow = netpol(
        "allow-ingress", selector={"matchLabels": {"app": "web"}}, ingress=[{"from": [{"namespaceSelector": {}}]}]
    )
    ds = {"daemonsets": CALICO}
    assert (
        mine(healthy(objects={"networkpolicies": [netpol(), allow], **ds})) == []
    )  # deny-all plus an allow: the usual pattern
    assert (
        mine(healthy(objects={"networkpolicies": [netpol(ingress=[{}])], **ds})) == []
    )  # one rule that matches everything
    assert mine(healthy(objects={"networkpolicies": [netpol(types=("Egress",), egress=[])], **ds})) == []  # egress only
    assert mine(healthy(objects={"networkpolicies": [netpol(selector={"matchLabels": {"app": "other"}})], **ds})) == []
    assert mine(healthy(objects={"networkpolicies": [netpol(ns="elsewhere")], **ds})) == []
    flannel = {"daemonsets": [daemonset("kube-flannel-ds")]}
    assert mine(healthy(objects={"networkpolicies": [netpol()], **flannel})) == []  # flannel does not enforce policies
    hostnet = healthy(objects={"networkpolicies": [netpol()], **ds, "pods": [pod("web-6d9f-aaaaa", hostnet=True)]})
    assert mine(hostnet) == []  # host-network pods ignore policies


def test_a_policy_without_policytypes_defaults_to_ingress_and_still_denies():
    (f,) = mine(healthy(objects={"networkpolicies": [netpol(types=None)], "daemonsets": [daemonset("weave-net")]}))
    assert f.check == "networkpolicy_blocks_service"


# ── LoadBalancer ─────────────────────────────────────────────────────────────


def lb(n="web-lb", *, age=3600, ingress=None, **extra):
    s = svc(n, type="LoadBalancer", age=age, **extra)
    s["status"] = {"loadBalancer": {"ingress": ingress} if ingress else {}}
    return s


def test_a_loadbalancer_that_the_cloud_refused_is_broken_with_the_reason():
    msg = (
        "Error syncing load balancer: failed to ensure load balancer: "
        "could not find any suitable subnets for creating the ELB"
    )
    ev = event("Service", "web-lb", "SyncLoadBalancerFailed", msg, ago=200)
    (f,) = mine(healthy(objects={"services": [svc(), lb()], "events": [ev]}))
    assert (
        f.check == "loadbalancer_pending"
        and f.severity == "broken"
        and "shop/web-lb" in f.title
        and "suitable subnets" in " ".join(f.evidence)
    )


def test_a_loadbalancer_pending_without_any_event_is_only_a_notice_and_only_when_old():
    (f,) = mine(healthy(objects={"services": [svc(), lb(age=7200)]}))
    assert f.check == "loadbalancer_pending" and f.severity == "notice" and "MetalLB" in f.cause
    assert mine(healthy(objects={"services": [svc(), lb(age=600)]})) == []  # still provisioning
    assert mine(healthy(objects={"services": [svc(), lb(age=7200, ingress=[{"ip": "34.1.2.3"}])]})) == []
    assert mine(healthy(objects={"services": [svc(), lb(age=7200, loadBalancerClass="example.com/internal-lb")]})) == []


def test_a_service_is_not_called_empty_when_some_workloads_could_not_be_read():
    needs = base._CHECKS["service_selects_no_pods"].needs
    assert {"replicasets", "daemonsets", "jobs", "cronjobs"} <= set(needs)
    assert "gateways" in base._CHECKS["gateway_not_accepted"].needs
    assert "httproutes" in base._CHECKS["httproute_not_accepted"].needs
    assert base._CHECKS["conntrack_near_full"].metrics == ("node_conntrack",)


# ── review round ─────────────────────────────────────────────────────────────

QUEUE_PROXY = {
    "name": "queue-proxy",
    "ports": [
        {"name": "http-queueadm", "containerPort": 8022},
        {"name": "http-autometric", "containerPort": 9090},
        {"name": "http-usermetric", "containerPort": 9091},
        {"name": "queue-port", "containerPort": 8012},
    ],
}


def test_knative_private_service_targets_the_queue_proxys_named_ports():
    """Knative's private Service sends to ports the queue-proxy sidecar declares by name (queue-port, http-autometric:
    knative/serving pkg/reconciler/serverlessservice/resources/services.go and revision/resources/queue.go)."""
    rev = {"rev": "1"}
    pods = [pod("hello-1", rev, ports=((8080, "user-port"),), sidecars=[QUEUE_PROXY])]
    named = svc(
        "hello-00001-private",
        selector=rev,
        ports=[
            {"name": "http", "port": 80, "targetPort": "queue-port"},
            {"name": "http-autometric", "port": 9090, "targetPort": "http-autometric"},
        ],
    )
    assert mine(healthy(objects={"pods": pods, "services": [svc(), named]})) == []
    numeric = svc("hello-private", selector=rev, ports=[{"port": 80, "targetPort": 8012}])
    assert mine(healthy(objects={"pods": pods, "services": [svc(), numeric]})) == []
    gone = svc("hello-x", selector=rev, ports=[{"port": 80, "targetPort": "no-such-port"}])
    (f,) = mine(healthy(objects={"pods": pods, "services": [svc(), gone]}))
    assert f.check == "service_target_port_unmatched" and "no-such-port" in f.title


def test_a_pod_declaring_only_metrics_ports_proves_nothing_about_the_service_port():
    only_metrics = [
        pod("api-1", {"a": "1"}, ports=((9090, "metrics"),)),
        pod("api-2", {"a": "1"}, ports=((9090, "metrics"),)),
    ]
    api = svc("api", selector={"a": "1"}, ports=[{"port": 80, "targetPort": 8080}])
    assert mine(healthy(objects={"pods": only_metrics, "services": [svc(), api]})) == []
    exporter = {"name": "exporter", "ports": [{"containerPort": 9187}]}
    two = [pod("db-1", {"a": "2"}, ports=((5432, ""),), sidecars=[exporter])]
    db = svc("db", selector={"a": "2"}, ports=[{"port": 5432, "targetPort": 5432}])
    assert mine(healthy(objects={"pods": two, "services": [svc(), db]})) == []


def test_a_multus_pod_naming_a_missing_attachment_is_not_a_dead_cni_agent():
    msg = (
        'Failed to create pod sandbox: rpc error: code = Unknown desc = failed to setup network for sandbox "ab12": '
        'plugin type="multus" name="multus-cni-network" failed (add): cannot find a network-attachment-definition '
        '(macvlan) in namespace (shop): network-attachment-definitions.k8s.cni.cncf.io "macvlan" not found'
    )
    pods = [stuck("vm-1"), stuck("vm-2")]
    evs = [event("Pod", p["metadata"]["name"], "FailedCreatePodSandBox", msg, ago=30) for p in pods]
    (f,) = by(mine(healthy(objects={"pods": pods, "events": evs})), "pods_stuck_creating_sandbox")
    assert "NetworkAttachmentDefinition" in f.title and "macvlan" in " ".join(f.evidence)
    assert "not running" not in f.cause and "agent" not in f.cause


def test_a_cni_plugin_that_refuses_is_quoted_not_blamed_on_the_agent():
    msg = (
        'Failed to create pod sandbox: plugin type="calico" name="k8s-pod-network" failed (add): error getting '
        "ClusterInformation: connection is unauthorized: Unauthorized"
    )
    (f,) = mine(
        healthy(
            objects={"pods": [stuck("a-1")], "events": [event("Pod", "a-1", "FailedCreatePodSandBox", msg, ago=30)]}
        )
    )
    assert "calico" in " ".join(f.evidence) and "Unauthorized" in " ".join(f.evidence)
    assert "not ready on their node" not in f.title and "not running" not in f.cause
    refused = (
        'Failed to create pod sandbox: plugin type="aws-cni" failed (add): add cmd: Error received from AddNetwork '
        "gRPC call: rpc error: code = Unavailable desc = connection error: dial tcp 127.0.0.1:50051: connect: "
        "connection refused"
    )
    (g,) = mine(
        healthy(objects={"pods": [stuck("a-1")], "events": [event("Pod", "a-1", "FailedCreatePodSandBox", refused)]})
    )
    assert "CNI" in g.title  # the agent behind that socket really is down


def test_a_gateway_with_one_bad_listener_names_it_and_says_only_it_is_affected():
    listeners = [
        {"name": "http", "conditions": [{"type": "ResolvedRefs", "status": "True", "reason": "ResolvedRefs"}]},
        {
            "name": "admin-https",
            "conditions": [
                {"type": "ResolvedRefs", "status": "False", "reason": "InvalidCertificateRef", "message": "not found"}
            ],
        },
    ]
    (f,) = mine(healthy(objects={"gateways": [gateway(listeners=listeners)]}))
    assert "admin-https" in f.title and "only" in f.title and "no traffic reaches its routes" not in f.title
    assert f.severity == "broken"


def test_an_ingress_that_already_has_an_address_is_being_served_whatever_its_class_object_says():
    served = ingress(cls="contour")
    served["status"] = {"loadBalancer": {"ingress": [{"ip": "34.1.1.1"}]}}
    assert mine(healthy(objects={"ingresses": [served, ingress("b", cls="contour", host="b.example.com")]}))[
        0
    ].title.startswith("Ingress shop/b")
    assert by(mine(healthy(objects={"ingresses": [served]})), "ingress_class_missing") == []


def test_a_role_service_with_no_pod_of_that_role_is_a_notice_not_a_typo():
    """Zalando postgres-operator creates <cluster>-repl with a spilo-role=replica selector even with one instance
    (pkg/cluster/k8sres.go generateService); Patroni sets the role label on the pods at run time."""
    labels = {"application": "spilo", "cluster-name": "acid-db"}
    master = pod("acid-db-0", {**labels, "spilo-role": "master"}, ns="db")
    repl = svc("acid-db-repl", ns="db", selector={**labels, "spilo-role": "replica"})
    sts = workload("StatefulSet", "acid-db", ns="db", labels=labels, replicas=1)
    (f,) = by(
        mine(healthy(objects={"pods": [master], "services": [svc(), repl], "statefulsets": [sts]})),
        "service_selects_no_pods",
    )
    assert f.severity == "notice" and "role" in f.cause
    typo = svc("acid-db-x", ns="db", selector={**labels, "cluster-name": "acid-dbb"})
    (g,) = by(
        mine(healthy(objects={"pods": [master], "services": [svc(), typo], "statefulsets": [sts]})),
        "service_selects_no_pods",
    )
    assert g.severity in ("broken", "at_risk")


def test_conntrack_only_says_connections_are_dropped_when_the_table_is_full():
    (f,) = mine(healthy(metrics={"node_conntrack": metric(0.81, node="node-1")}))
    assert "81%" in f.title and "dropped" not in f.title and "reset" not in f.title and f.severity == "at_risk"
    (g,) = mine(healthy(metrics={"node_conntrack": metric(0.97, node="node-1")}))
    assert "dropped" in g.title
    rows = [{"metric": {"node": f"n{i}"}, "value": [NOW, "0.9"]} for i in range(8)]
    (h,) = mine(healthy(metrics={"node_conntrack": rows}))
    assert "3 more" in " ".join(h.evidence)


def test_cni_pods_in_openshift_ovn_kubernetes_are_looked_at():
    pods = [
        ds_pod("ovnkube-node", f"node-{i}", ns="openshift-ovn-kubernetes", ready=False, ready_since=3600)
        for i in (1, 2, 3)
    ]
    ds = daemonset("ovnkube-node", ns="openshift-ovn-kubernetes", ready_n=0)
    (f,) = mine(healthy(objects={"pods": pods, "daemonsets": [ds]}))
    assert f.check == "network_daemonset_not_ready" and f.severity == "broken" and "ovnkube-node" in f.title


def aws_node(enforcing):
    ds = daemonset("aws-node")
    agent = {"name": "aws-eks-nodeagent", "args": [f"--enable-network-policy={'true' if enforcing else 'false'}"]}
    ds["spec"] = {"template": {"spec": {"containers": [{"name": "aws-node"}, agent]}}}
    return ds


def test_network_policy_is_only_trusted_where_the_cni_enforces_it():
    """aws-node enforces only with --enable-network-policy=true (docs.aws.amazon.com/eks/latest/userguide/
    cni-network-policy-configure.html; the shipped manifest has it false); kindnet's manifest reads NetworkPolicies
    (kubernetes-sigs/kind pkg/build/nodeimage/const_cni.go); flannel enforces nothing."""
    deny = {"networkpolicies": [netpol()]}
    assert mine(healthy(objects={**deny, "daemonsets": [aws_node(False)]})) == []
    (f,) = mine(healthy(objects={**deny, "daemonsets": [aws_node(True)]}))
    assert f.check == "networkpolicy_blocks_service"
    (g,) = mine(healthy(objects={**deny, "daemonsets": [daemonset("kindnet")]}))
    assert g.check == "networkpolicy_blocks_service"
    (h,) = mine(healthy(objects={**deny, "daemonsets": [daemonset("anetd")]}))
    assert h.check == "networkpolicy_blocks_service"
    assert mine(healthy(objects={**deny, "daemonsets": [daemonset("kube-flannel-ds")]})) == []


def test_findings_that_are_cut_say_how_many_more_there_are():
    missing = [ingress(f"i{i}", service=f"gone-{i}", host=f"h{i}.example.com") for i in range(7)]
    found = mine(healthy(objects={"ingresses": missing}))
    assert len(found) == 1 and "7" in found[0].title and "more" in " ".join(found[0].evidence)
    bad_ports = [svc(f"s{i}", selector={"app": f"a{i}"}, ports=[{"port": 80, "targetPort": "nope"}]) for i in range(6)]
    pods = [pod(f"p{i}", {"app": f"a{i}"}) for i in range(6)]
    found = mine(healthy(objects={"services": [svc(), *bad_ports], "pods": pods}))
    assert len(found) == 1 and "6" in found[0].title and "more" in " ".join(found[0].evidence)
    gws = [gateway(f"g{i}", accepted="False", reason="InvalidParameters") for i in range(6)]
    found = mine(healthy(objects={"gateways": gws}))
    assert len(found) == 1 and "6" in found[0].title
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off"}
    crashing = [pod(f"web-6d9f-{i}", ready=False, restarts=9, waiting=waiting, ready_since=3600) for i in range(7)]
    (f,) = mine(healthy(objects={"pods": crashing}))
    assert "3 more" in " ".join(f.evidence)
    many = [
        pod(f"c{i}", {"app": f"c{i}"}, ready=False, restarts=9, waiting=waiting, ready_since=3600) for i in range(8)
    ]
    svcs = [svc(f"c{i}", selector={"app": f"c{i}"}) for i in range(8)]
    (g,) = mine(healthy(objects={"pods": many, "services": svcs, "ingresses": []}))
    assert "8 Services have no ready pods" in g.title and "CrashLoopBackOff" in g.title and len(g.covers) == 8
    assert "3 more" in " ".join(g.evidence)


def test_service_findings_cover_the_unready_pods_and_fold_under_the_pod_network():
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off"}
    crashing = [pod(f"web-6d9f-{i}", ready=False, restarts=9, waiting=waiting, ready_since=3600) for i in range(6)]
    raw = list(network.service_pods_not_ready(healthy(objects={"pods": crashing})))
    (f,) = raw
    assert f.covers == {f"shop/pod/web-6d9f-{i}" for i in range(6)} and f.namespaces == ["shop"]
    # the same pods stuck for want of an IP: the sandbox finding is the root, the Service finding is listed under it
    stuck_pods = [stuck(f"web-6d9f-{i}") for i in range(3)]
    evs = [event("Pod", p["metadata"]["name"], "FailedCreatePodSandBox", IP, ago=30) for p in stuck_pods]
    (g,) = mine(healthy(objects={"pods": stuck_pods, "events": evs}))
    assert g.check == "pods_stuck_creating_sandbox" and [a["check"] for a in g.also] == ["service_pods_not_ready"]
    assert g.covers == {f"shop/pod/web-6d9f-{i}" for i in range(3)}


def test_a_down_cni_pod_covers_the_pods_it_strands_and_they_fold_under_it():
    waiting = {"reason": "CrashLoopBackOff", "message": "back-off"}
    pods = [
        ds_pod("aws-node", "node-1"),
        ds_pod("aws-node", "node-2", ready=False, ready_since=3600, waiting=waiting, restarts=9),
        ds_pod("aws-node", "node-3"),
        pod("web-6d9f-aaaaa", node="node-2", ready=False, ready_since=3600),
    ]
    snap = healthy(objects={"pods": pods, "daemonsets": [daemonset("aws-node", ready_n=2)]})
    (f,) = mine(snap)
    assert f.check == "network_daemonset_not_ready" and f.namespaces == []
    assert f.covers == {"kube-system/pod/aws-node-node-2", "shop/pod/web-6d9f-aaaaa"}
    assert [a["check"] for a in f.also] == ["service_pods_not_ready"]


def test_network_ranks_and_namespaces():
    ranks = {n: c.rank for n, c in base._CHECKS.items() if c.fn.__module__ == network.__name__}
    assert ranks["network_daemonset_not_ready"] == ranks["pods_stuck_creating_sandbox"] == 20
    assert {
        ranks[n] for n in ("service_selects_no_pods", "service_pods_not_ready", "service_target_port_unmatched")
    } == {80}
    assert ranks["ingress_backend_missing"] == ranks["conntrack_near_full"] == ranks["loadbalancer_pending"] == 50
    (f,) = mine(healthy(objects={"ingresses": [ingress(service="gone")]}))
    assert f.namespaces == ["shop"]
    (g,) = mine(healthy(metrics={"node_conntrack": metric(0.97, node="node-1")}))
    assert g.namespaces == []
    evs = [event("Service", "web-lb", "SyncLoadBalancerFailed", "quota", ago=200)]
    (h,) = mine(healthy(objects={"services": [svc(), lb()], "events": evs}))
    assert h.namespaces == ["shop"]


def test_the_service_checks_are_fast_with_ten_thousand_pods_and_five_thousand_services():
    """The reviewer's figures: 10,000 pods and 5,000 Services in one namespace took 10, 54 and 55 seconds."""
    import time

    big = {
        "pods": [pod(f"p{i}", {"app": f"a{i % 5000}"}, ns="big") for i in range(10000)],
        "services": [svc(f"s{i}", ns="big", selector={"app": f"a{i}"}) for i in range(5000)],
        "deployments": [],
        "statefulsets": [],
        "ingresses": [],
        "events": [],
    }
    snap = healthy(objects=big)
    for fn in (
        network.service_selects_no_pods,
        network.service_pods_not_ready,
        network.service_target_port_unmatched,
        network.networkpolicy_blocks_service,
    ):
        started = time.perf_counter()
        list(fn(snap))
        assert time.perf_counter() - started < 2.0, fn.__name__


def test_a_pending_loadbalancer_says_its_age_in_a_unit_a_person_reads():
    (f,) = mine(healthy(objects={"services": [svc(), lb(age=5 * DAY)]}))
    assert "5 days" in f.title
    (g,) = mine(healthy(objects={"services": [svc(), lb(age=7200)]}))
    assert "2 hours" in g.title


# ── Calico: which nodes tell each other their routes ─────────────────────────

MASTER = "node-role.kubernetes.io/master"


def calico(peers, *, mesh=False, pools=({"ipipMode": "Always"},), labels=({"node-role.kubernetes.io/control-plane": ""}, {}, {}),
           runs=None, backend="bird"):
    """``runs``: the nodes (by number) with a calico-node pod; all of them by default."""
    agents = [{"metadata": {"name": f"calico-node-{i}", "namespace": "kube-system"}, "spec": {"nodeName": f"n{i}", "containers": [
        {"name": "calico-node", "env": [{"name": "CALICO_NETWORKING_BACKEND", "value": backend}]}]}}
        for i in (range(len(labels)) if runs is None else runs)]
    return Snapshot(now=NOW, objects={
        "pods": agents, "nodes": [{"metadata": {"name": f"n{i}", "labels": {"kubernetes.io/hostname": f"n{i}", **lab},
                                   "annotations": {"projectcalico.org/IPv4Address": f"10.0.0.{i + 1}/24"}}} for i, lab in enumerate(labels)],
        "bgpconfigurations": [{"metadata": {"name": "default"}, "spec": {"nodeToNodeMeshEnabled": mesh}}],
        "bgppeers": [{"metadata": {"name": f"peer-{i}"}, "spec": p} for i, p in enumerate(peers)],
        "ippools": [{"metadata": {"name": f"pool-{i}"}, "spec": p} for i, p in enumerate(pools)]})


def test_outage_reddit_route_reflectors_chosen_by_a_label_that_is_gone():
    rr = {"nodeSelector": "all()", "peerSelector": f"has({MASTER})"}
    [f] = by(mine(calico([rr])), "calico_nodes_without_peers")
    assert (f.severity, f.ref) == ("broken", "bgppeer/peer-0")
    assert MASTER in f.cause and "1.24" in f.cause and "control-plane" in f.next_step and f.affects == 3
    well = calico([rr], labels=({MASTER: ""}, {}, {}))
    assert by(mine(well), "calico_nodes_without_peers") == []


def test_calico_nodes_that_do_have_a_way_to_learn_routes_are_silent():
    rr = {"nodeSelector": "all()", "peerSelector": "route-reflector == 'true'"}
    for i, s in enumerate([
        calico([rr], mesh=True),  # every node talks to every other
        calico([rr], pools=({"vxlanMode": "Always"},)),  # routes do not travel over BGP
        calico([{"peerIP": "10.0.0.1", "asNumber": 64512}]),  # a router outside the cluster passes them on
        calico([rr], labels=({"route-reflector": "true"}, {}, {})),
        calico([rr], labels=({},)),  # one node: nobody to reach
    ]):
        assert by(mine(s), "calico_nodes_without_peers") == [], i
    assert by(mine(Snapshot(now=NOW, objects={"nodes": [], "pods": []})), "calico_nodes_without_peers") == []  # no Calico


def test_calico_settings_that_may_not_be_read_are_said_only_where_calico_runs():
    denied = {"bgppeers": "no permission", "bgpconfigurations": "no permission", "ippools": "no permission"}
    s = Snapshot(now=NOW, missing=denied, objects={"nodes": [], "pods": [{"metadata": {"name": "calico-node-x", "namespace": "kube-system"}}]})
    try:
        list(network.calico_nodes_without_peers(s))
    except base.NotChecked as e:
        assert "no permission" in str(e)
    else:
        raise AssertionError("a Calico that could not be read must not pass for a working one")
    s.objects["pods"] = []
    assert list(network.calico_nodes_without_peers(s)) == []


def test_calico_names_the_nodes_that_are_cut_off_when_others_are_not():
    per_rack = [{"nodeSelector": "rack == 'a'", "peerSelector": "rr in {'a'}"}, {"nodeSelector": "rack == 'b'", "peerSelector": "rr in {'b'}"}]
    s = calico(per_rack, labels=({"rack": "a", "rr": "a"}, {"rack": "a"}, {"rack": "b"}, {"rack": "b"}))
    [f] = by(mine(s), "calico_nodes_without_peers")
    assert f.severity == "broken" and "n2, n3" in f.title and f.ref == "bgppeer/peer-1"


def test_calico_selectors():
    on = network.calico_selects
    lab = {"a": "1", "zone/x": "eu-west"}
    yes = ["all()", "", "has(a)", "!has(b)", "a == '1'", 'a == "1"', "b != '1'", "a in {'1','2'}", "a not in {'3'}", "zone/x starts with 'eu'",
           "has(b) || has(a)", "has(a) && (has(b) || a == '1')", "!(has(b))", "zone/x contains 'west'", "zone/x ends with 'st'"]
    no = ["has(b)", "a == '2'", "a != '1'", "a in {'2'}", "has(a) && has(b)", "!has(a)", "global()"]
    assert [x for x in yes if not on(x, lab)] == [] and [x for x in no if on(x, lab)] == []
    for bad in ("has(", "a ~ 'b'", "a == '1' has(b)"):
        try:
            on(bad, lab)
        except base.NotChecked:
            continue
        raise AssertionError(bad)


def test_calico_adds_the_way_back_to_a_reflector_named_by_its_address():
    """A BGPPeer with peerIP that is a node's own address: Calico configures that node's side by itself."""
    labels = ({"rr": "true"}, {}, {})
    to_rr = {"nodeSelector": "!has(rr)", "peerIP": "10.0.0.1", "asNumber": 64512}
    assert by(mine(calico([to_rr], labels=labels)), "calico_nodes_without_peers") == []
    assert by(mine(calico([{**to_rr, "peerIP": "10.0.0.1:179"}], labels=labels)), "calico_nodes_without_peers") == []
    [f] = by(mine(calico([{**to_rr, "reversePeering": "Manual"}], labels=labels)), "calico_nodes_without_peers")
    assert f.affects == 1  # only then is the reflector really on its own


def test_calico_pools_for_load_balancers_are_not_the_pod_network():
    pools = ({"vxlanMode": "Always"}, {"allowedUses": ["LoadBalancer"]})
    assert by(mine(calico([], pools=pools)), "calico_nodes_without_peers") == []


def test_calico_judges_only_the_nodes_it_runs_on():
    rr = {"nodeSelector": "has(calico)", "peerSelector": "has(calico)"}
    assert by(mine(calico([], runs=())), "calico_nodes_without_peers") == []  # settings left over from another network
    with_virtual = calico([rr], labels=({"calico": ""}, {"calico": ""}, {}), runs=(0, 1))
    assert by(mine(with_virtual), "calico_nodes_without_peers") == []
    assert by(mine(calico([], backend="vxlan")), "calico_nodes_without_peers") == []  # BGP is not in use
    assert by(mine(calico([], backend="none")), "calico_nodes_without_peers") == []


def test_calico_backend_kept_in_a_configmap():
    s = calico([])
    for p in s.objects["pods"]:
        p["spec"]["containers"][0]["env"] = [{"name": "CALICO_NETWORKING_BACKEND", "valueFrom": {
            "configMapKeyRef": {"name": "calico-config", "key": "calico_backend"}}}]
    s.objects["configmaps"] = [{"metadata": {"name": "calico-config", "namespace": "kube-system"}, "data": {"calico_backend": "vxlan"}}]
    assert by(mine(s), "calico_nodes_without_peers") == []
    s.objects["configmaps"][0]["data"]["calico_backend"] = "bird"
    assert len(by(mine(s), "calico_nodes_without_peers")) == 1



def test_outage_reddit_as_they_had_it_reflectors_among_themselves_and_everyone_else_to_them():
    mesh = {"nodeSelector": f"has({MASTER})", "peerSelector": f"has({MASTER})", "peerIP": "", "asNumber": 0}
    to_them = {"nodeSelector": f"!has({MASTER})", "peerSelector": f"has({MASTER})"}
    for peers in ([mesh, to_them], [mesh]):
        [f] = by(mine(calico(peers)), "calico_nodes_without_peers")
        assert f.severity == "broken" and f.affects == 3 and MASTER in f.cause and "1.24" in f.cause
        assert f.next_step.startswith("Put the label")
    [f] = by(mine(calico([mesh, to_them])), "calico_nodes_without_peers")
    assert "peer-0" in f.next_step and "peer-1" in f.next_step  # both look for the label, so both must change
