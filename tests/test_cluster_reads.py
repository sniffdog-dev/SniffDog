"""The agent can read what breaks a workload (settings, probes, scheduling, Services, ConfigMaps, history), and
never a secret."""

import json
from types import SimpleNamespace as NS

from sniffdog.cluster import ClusterReader


def _dep(revision="3", image="shop/checkout:2.0", env=None):
    return {
        "metadata": {"name": "checkout", "namespace": "shop", "uid": "u-1",
                     "annotations": {"deployment.kubernetes.io/revision": revision,
                                     "kubectl.kubernetes.io/last-applied-configuration": "PASSWORD=hunter2"}},
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": "checkout"}},
            "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
            "template": {"metadata": {"labels": {"app": "checkout"}}, "spec": {
                "nodeSelector": {"disk": "ssd"},
                "tolerations": [{"key": "gpu", "operator": "Exists"}],
                "volumes": [{"name": "conf", "configMap": {"name": "checkout-config"}},
                            {"name": "tls", "secret": {"secretName": "checkout-tls"}}],
                "initContainers": [{"name": "migrate", "image": "shop/migrate:1", "args": ["--password", "hunter2"]}],
                "containers": [{
                    "name": "app", "image": image, "command": ["/app"], "args": ["--port", "8080", "--token=hunter2"],
                    "env": env if env is not None else [
                        {"name": "MODE", "value": "prod"},
                        {"name": "DATABASE_URL", "value": "postgres://app:hunter2@db:5432/shop"},
                        {"name": "API_KEY", "value": "hunter2"},
                        {"name": "PW", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}},
                        {"name": "REGION", "valueFrom": {"configMapKeyRef": {"name": "checkout-config", "key": "r"}}},
                    ],
                    "envFrom": [{"configMapRef": {"name": "checkout-env"}}, {"secretRef": {"name": "checkout-secret"}}],
                    "ports": [{"containerPort": 8080, "name": "http"}],
                    "readinessProbe": {"httpGet": {"path": "/ready", "port": 8081, "httpHeaders": [
                        {"name": "Authorization", "value": "Basic aHVudGVyMjpodW50ZXIy"}]}, "periodSeconds": 5},
                    "livenessProbe": {"exec": {"command": ["redis-cli", "-a", "hunter2", "ping"]}},
                }],
            }},
        },
        "status": {"replicas": 2, "readyReplicas": 0, "availableReplicas": 0, "conditions": [
            {"type": "Available", "status": "False", "reason": "MinimumReplicasUnavailable"}]},
    }


def _rs(revision, image, env=None, uid="u-1", replicas=0):
    template = _dep(revision, image, env)["spec"]["template"]
    template["metadata"]["labels"]["pod-template-hash"] = f"h{revision}"
    return {"metadata": {"name": f"checkout-h{revision}", "namespace": "shop",
                         "annotations": {"deployment.kubernetes.io/revision": revision},
                         "ownerReferences": [{"kind": "Deployment", "name": "checkout", "uid": uid}]},
            "spec": {"replicas": replicas, "template": template}, "status": {"readyReplicas": 0}}


SERVICE = {"metadata": {"name": "checkout", "namespace": "shop"},
           "spec": {"type": "ClusterIP", "selector": {"app": "checkout"},
                    "ports": [{"port": 80, "targetPort": 9090, "protocol": "TCP"}]}}
OTHER = {"metadata": {"name": "billing", "namespace": "shop"}, "spec": {"selector": {"app": "billing"}, "ports": []}}
CONFIG = {"metadata": {"name": "checkout-config", "namespace": "shop"},
          "data": {"r": "eu", "app.yaml": "db:\n  host: db\n  password: hunter2\n", "api_key": "hunter2"},
          "binaryData": {"blob": "aHVudGVyMg=="}}
SLICES = {"items": [{"endpoints": [{"conditions": {"ready": False}}, {"conditions": {"ready": True}}]}]}


def _reader(*, replicasets=None, services=None, config=CONFIG, events=None):
    core = NS(
        list_namespaced_service=lambda ns, **kw: {"items": services if services is not None else [SERVICE, OTHER]},
        read_namespaced_service=lambda n, ns: SERVICE,
        read_namespaced_config_map=lambda n, ns: config,
        list_namespaced_config_map=lambda ns: {"items": [config]},
        list_namespaced_resource_quota=lambda ns: {"items": []},
        read_namespaced_resource_quota=lambda n, ns: {
            "metadata": {"name": "q", "namespace": "shop"}, "spec": {"hard": {"pods": "2"}},
            "status": {"hard": {"pods": "2"}, "used": {"pods": "2"}}},
    )
    apps = NS(read_namespaced_deployment=lambda n, ns: _dep(),
              list_namespaced_replica_set=lambda ns, **kw: {"items": replicasets if replicasets is not None else [
                  _rs("3", "shop/checkout:2.0", replicas=2), _rs("2", "shop/checkout:1.9", env=[]),
                  _rs("9", "other/thing:1", uid="someone-else")]})
    networking = NS(read_namespaced_network_policy=lambda n, ns: {
        "metadata": {"name": "deny", "namespace": "shop"},
        "spec": {"podSelector": {"matchLabels": {"app": "checkout"}}, "policyTypes": ["Ingress"], "ingress": []}})
    discovery = NS(list_namespaced_endpoint_slice=lambda ns, **kw: SLICES)
    return ClusterReader(core=core, apps=apps, prometheus_url="", networking=networking, discovery=discovery)


def test_a_deployment_is_described_with_what_can_break_it():
    out = _reader().describe("deployment", "checkout", "shop")
    for wanted in ('"--port"', "8080", '"MODE"', "prod", "/ready", "8081", "redis-cli", "nodeSelector", "ssd",
                   "tolerations", "RollingUpdate", "checkout-config", "checkout-tls", "migrate"):
        assert wanted in out, wanted
    assert "hunter2" not in out and "aHVudGVy" not in out
    assert "secret db/password" in out  # where it comes from, never what it is
    assert "last-applied" not in out


def test_a_deployment_names_its_services_their_endpoints_and_its_history():
    out = _reader().describe("deployment", "checkout", "shop")
    detail = json.loads(out.split("DETAIL:\n", 1)[1])
    (svc,) = detail["services"]
    assert svc["name"] == "checkout" and svc["endpoints"] == {"ready": 1, "not_ready": 1}
    assert svc["ports"][0]["targetPort"] == 9090
    revisions = [h["revision"] for h in detail["history"]]
    assert revisions == [3, 2]  # newest first, only its own
    assert detail["history"][0]["current"] is True
    assert any("env API_KEY" in w for w in detail["history"][1]["differs_from_current"])


def test_a_long_answer_stays_within_the_cap():
    env = [{"name": f"SETTING_{i}", "value": "x" * 500} for i in range(60)]
    reader = _reader()
    reader._apps.read_namespaced_deployment = lambda n, ns: _dep(env=env)
    assert len(reader.describe("deployment", "checkout", "shop")) < 6200


def test_a_config_map_is_read_with_its_secrets_hidden():
    out = _reader().describe("configmap", "checkout-config", "shop")
    assert "host: db" in out and "eu" in out and "blob" in out
    assert "hunter2" not in out and "aHVudGVyMg" not in out


def test_config_maps_are_listed_by_key_name_only():
    out = _reader().get("configmaps", "shop")
    assert "checkout-config" in out and "app.yaml" in out
    assert "hunter2" not in out and "host: db" not in out


def test_services_are_listed_with_their_endpoints():
    out = _reader().get("services", "shop")
    assert "checkout" in out and "app=checkout" in out and "1 ready" in out


def test_a_service_policy_and_quota_can_be_described():
    reader = _reader()
    assert '"targetPort":9090' in reader.describe("service", "checkout", "shop").replace(" ", "")
    assert "podSelector" in reader.describe("networkpolicy", "deny", "shop")
    assert "used" in reader.describe("resourcequota", "q", "shop")


def test_replicasets_are_listed_with_their_revision():
    out = _reader().get("replicasets", "shop")
    assert "revision=3" in out and "shop/checkout:1.9" in out


def test_no_read_ever_asks_for_a_secret():
    reader = _reader()
    reader._core.read_namespaced_secret = lambda *a, **k: (_ for _ in ()).throw(AssertionError("a Secret was read"))
    reader.describe("deployment", "checkout", "shop")
    assert "unsupported kind" in reader.describe("secret", "db", "shop")
    assert "unsupported kind" in reader.get("secrets", "shop")


def test_a_cluster_that_will_not_list_services_still_describes_the_deployment():
    reader = _reader()

    def no(*a, **k):
        err = RuntimeError("forbidden")
        err.status = 403
        raise err

    reader._core.list_namespaced_service = no
    out = reader.describe("deployment", "checkout", "shop")
    assert "could not be read" in out and '"MODE"' in out


def test_checking_a_workload_shows_the_same_things_to_other_agents():
    from sniffdog import look

    reader = _reader()
    k = NS(core=reader._core, apps=reader._apps, net=reader._networking, discovery=reader._discovery)
    details = look._details(k, _dep(), "shop")
    text = json.dumps(details)
    for wanted in ("--port", "/ready", "nodeSelector", "host: db", '"revision": 2', '"ready": 1'):
        assert wanted in text, wanted
    assert "hunter2" not in text and "aHVudGVy" not in text


def test_logs_keep_trace_ids_and_lose_passwords():
    line = "trace=4bf92f3577b34da6a3ce929d0e0e4736 connecting postgres://app:hunter2@db/shop"
    reader = ClusterReader(core=NS(read_namespaced_pod_log=lambda *a, **k: line), apps=NS(), prometheus_url="")
    out = reader.logs("p", "shop")
    assert "4bf92f3577b34da6a3ce929d0e0e4736" in out and "hunter2" not in out
