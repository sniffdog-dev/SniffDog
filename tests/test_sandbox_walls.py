"""What reaches out of a sandbox: nothing that is made inside, no storage, no machine; and what is left of it afterwards."""

import base64
import json
import subprocess
import sys
import time
from types import SimpleNamespace as NS

import pytest

from backend.harness import sandboxes as S
from sniffdog import sandbox_cli as C

SID = "sbx-ab3k"
SPACE = "sniffdog-sbx-ab3k"


class Said(Exception):
    def __init__(self, status, message=""):
        super().__init__(f"({status}) {message}")
        self.status, self.reason, self.body = status, "", json.dumps({"message": message})


BASELINE = ('pods "sniffdog-may-this-run" is forbidden: violates PodSecurity "baseline:latest": hostPath volumes (volume "v"), privileged '
            '(container "app" must not set securityContext.privileged=true)')


# ── the walls hold everything that is made inside ───────────────────

def held(policy, labels):
    """Whether a NetworkPolicy picks a pod with these labels (its matchExpressions, as Kubernetes reads them)."""
    ok = {"NotIn": lambda e: labels.get(e["key"]) not in e["values"], "Exists": lambda e: e["key"] in labels}
    return all(ok[e["operator"]](e) for e in policy["spec"]["podSelector"]["matchExpressions"])


@pytest.mark.parametrize("labels", [
    {"app": "web"}, {}, {"app": "vcluster"}, {"app": "vcluster", "vcluster.loft.sh/release": SID},
    {"app": "vcluster", "release": SID}])  # what a version that passes "release" on would make of it
def test_no_label_that_somebody_inside_chooses_lets_a_pod_out(labels):
    made_inside = {**labels, S.MADE_INSIDE: SID, "vcluster.loft.sh/namespace": "default"}
    walls = S.walls_bodies(SID)
    assert any(held(w, made_inside) for w in walls)
    assert [w["spec"]["egress"] for w in walls] == [[{"to": [{"podSelector": {}}]}]] * 2


def test_only_the_control_plane_reaches_the_real_api():
    assert not any(held(w, {"app": "vcluster", "release": SID}) for w in S.walls_bodies(SID))


def test_the_probe_wears_the_control_planes_label():
    assert S.probe_pod([], "dns:53")["metadata"]["labels"]["app"] == "vcluster"


def test_the_namespace_lets_no_pod_reach_into_a_machine_and_takes_only_so_much():
    assert S.namespace_body(SID, "shop/web", 0)["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "baseline"
    big = {"spec": {"template": {"spec": {"containers": [{"name": "a", "resources": {"requests": {"cpu": "3", "memory": "6Gi"}}}]}}}}
    for dep, cpu, memory in (({}, "4", "8Gi"), (big, "13", "26Gi")):
        quota, sizes = S.limits_bodies(SID, dep)
        assert quota["spec"]["hard"] == {"pods": "25", "requests.cpu": cpu, "requests.memory": memory, "persistentvolumeclaims": "0",
                                         "services.nodeports": "0", "services.loadbalancers": "0"}
        assert "default" not in sizes["spec"]["limits"][0]  # a copy without limits stays without


def test_the_virtual_cluster_gets_no_disk_and_no_right_outside_its_namespace():
    said = S.settings((0, 38, 1), ["pull-regcred"])
    assert said["controlPlane"]["statefulSet"]["persistence"]["volumeClaim"]["enabled"] is False
    assert said["sync"]["toHost"]["persistentVolumeClaims"]["enabled"] is False
    assert said["rbac"] == {"clusterRole": {"enabled": False}, "enableVolumeSnapshotRules": {"enabled": False}}
    assert said["policies"]["podSecurityStandard"] == "baseline" and said["telemetry"]["enabled"] is False
    assert said["controlPlane"]["advanced"]["workloadServiceAccount"]["imagePullSecrets"] == [{"name": "pull-regcred"}]
    assert "enableVolumeSnapshotRules" not in S.settings((0, 24))["rbac"]  # an older one refuses what it doesn't know
    assert S.version_of("vcluster version 0.38.1\n") == (0, 38, 1) and S.version_of("dev") == ()


def test_the_storage_rule_names_every_kind_that_is_not_the_pods_own():
    from kubernetes.client import V1Volume

    (policy, binding), (services, _) = S.rules()
    assert "externalIPs" in services["spec"]["validations"][0]["expression"]  # it would take an address over in the whole cluster
    rule = policy["spec"]["validations"][0]["expression"]
    named = {k for k in V1Volume.attribute_map.values() if f"!has(v.{k})" in rule}
    assert set(V1Volume.attribute_map.values()) - named == S._OWN_VOLUMES | {"name", "persistentVolumeClaim", "ephemeral", "gitRepo"}
    assert binding["spec"]["validationActions"] == ["Deny"] and policy["spec"]["failurePolicy"] == "Fail"


def test_an_agent_may_do_everything_with_the_copy_and_nothing_with_the_control_plane():
    account, reads, works = S.account_bodies("shop")
    assert reads["roleRef"]["name"] == "view" and [(ns, b["roleRef"]["name"]) for ns, b in works] == [("shop", "admin"), ("default", "admin")]
    assert [ns for ns, _ in S.account_bodies("default")[2]] == ["default"]
    raw = {"clusters": [{"name": "x", "cluster": {"certificate-authority-data": "Y2E="}}], "users": [{"name": "x", "user": {
        "client-certificate-data": "YQ==", "client-key-data": "Yg=="}}]}
    assert S.kubeconfig(raw, SID, 5000, "tok")["users"] == [{"name": "sniffdog-sandbox-ab3k", "user": {"token": "tok"}}]
    assert "client-key-data" in S.kubeconfig(raw, SID, 5000)["users"][0]["user"]


# ── what goes in ────────────────────────────────────────────────────

def workload(**pod):
    return {"metadata": {"name": "web", "namespace": "shop", "labels": {"app": "web"}}, "spec": {"replicas": 3, "selector": {"matchLabels": {
        "app": "web"}}, "template": {"metadata": {"labels": {"app": "web"}}, "spec": {"containers": [{"name": "app", "image": "shop/web:1"}], **pod}}}}


def test_no_storage_goes_in_and_each_piece_is_said():
    dep = workload(volumes=[
        {"name": "a", "hostPath": {"path": "/var/lib/pg"}}, {"name": "b", "nfs": {"server": "nas.prod", "path": "/pg"}},
        {"name": "c", "csi": {"driver": "secrets-store.csi.k8s.io", "readOnly": True}}, {"name": "d", "persistentVolumeClaim": {"claimName": "data"}},
        {"name": "e", "ephemeral": {"volumeClaimTemplate": {}}}, {"name": "f", "configMap": {"name": "web"}}, {"name": "g", "emptyDir": {}},
        {"name": "h"}, {"name": "i", "awsElasticBlockStore": {"volumeID": "vol-1"}}])
    body, notes = S.deployment_copy(dep)
    kinds = [next((k for k in v if k != "name"), "") for v in body["spec"]["template"]["spec"]["volumes"]]
    assert kinds == ["emptyDir"] * 5 + ["configMap", "emptyDir", "", "emptyDir"]
    assert notes == [f"volume {n} ({what}) is an empty folder in the sandbox: its data is not copied" for n, what in (
        ("a", "folder /var/lib/pg of its machine"), ("b", "nfs nas.prod:/pg"), ("c", "csi secrets-store.csi.k8s.io"), ("d", "claim data"),
        ("e", "a disk of its own"), ("i", "awsElasticBlockStore"))]
    assert dep["spec"]["template"]["spec"]["volumes"][0] == {"name": "a", "hostPath": {"path": "/var/lib/pg"}}  # the original is not touched


def test_what_would_not_run_in_there_is_left_out_and_said():
    dep = workload(priorityClassName="critical", imagePullSecrets=[{"name": "regcred"}], serviceAccountName="web", nodeName="n1", affinity={
        "nodeAffinity": {"x": 1}, "podAntiAffinity": {"y": 1}}, initContainers=[{"name": "i", "ports": [{"hostPort": 80, "containerPort": 80}]}])
    body, notes = S.deployment_copy(dep)
    pod = body["spec"]["template"]["spec"]
    assert not {"priorityClassName", "imagePullSecrets", "nodeName"} & set(pod) and pod["affinity"] == {"nodeAffinity": {"x": 1}}
    assert pod["initContainers"][0]["ports"] == [{"containerPort": 80}] and len(notes) == 3
    assert S.pull_secrets(dep) == ["regcred"] and "regcred" not in S.referenced(dep)[1]  # nobody inside gets to see it
    assert S.service_account(dep)["metadata"] == {"name": "web"} and S.service_account(workload()) is None
    assert S.walled_pod(body)["spec"].get("serviceAccountName") is None


@pytest.mark.parametrize("pod, words", [
    ({"initContainers": [{"name": "i", "securityContext": {"privileged": True}}]}, "container i is privileged"),
    ({"initContainers": [{"name": "i", "securityContext": {"capabilities": {"add": ["SYS_ADMIN", "NET_BIND_SERVICE"]}}}]},
     "container i has rights on its machine (SYS_ADMIN)"),
    ({"initContainers": [{"name": "i", "volumeDevices": [{"name": "d"}]}]}, "container i works on a raw disk"),
    ({"hostNetwork": True}, "it uses hostNetwork"), ({"hostPID": True}, "it shares the node's processes"),
    ({"initContainers": [{"name": "i", "securityContext": {"capabilities": {"add": ["CAP_CHOWN"]}}}]}, ""),
])
def test_what_reaches_into_a_machine_is_refused(pod, words):
    assert words in "; ".join(S.copy_blockers(workload(**pod))) and bool(S.copy_blockers(workload(**pod))) == bool(words)


# ── making one ──────────────────────────────────────────────────────

class Calls:
    """Stands in for one Kubernetes client: writes down what it is asked, and answers what a test gave it."""

    def __init__(self, log, **answers):
        self.log, self.answers = log, answers

    def __getattr__(self, name):
        def call(*args, **kw):
            self.log.append((name, args, kw))
            answer = self.answers.get(name, {})
            answer = answer(*args, **kw) if callable(answer) else answer
            if isinstance(answer, Exception):
                raise answer
            return answer
        return call


@pytest.fixture
def cluster(monkeypatch, tmp_path):
    """A host cluster that says yes, a vcluster CLI that works, and no process that is really started."""
    log, at = [], [time.time()]
    monkeypatch.setattr(C, "NOW", lambda: at[0])
    monkeypatch.setattr(C, "SLEEP", lambda s: at.__setitem__(0, at[0] + s))
    dep = workload(imagePullSecrets=[{"name": "regcred"}], serviceAccountName="web")
    core = Calls(log, create_namespaced_pod=lambda ns, body, dry_run=None: Said(403, BASELINE) if any("hostPath" in v for v in body[
        "spec"].get("volumes") or []) else {}, list_namespaced_service={"items": []}, read_namespaced_secret=lambda name, ns: {
        "metadata": {"name": name}, "type": "kubernetes.io/dockerconfigjson", "data": {".dockerconfigjson": "e30=", "config": base64.b64encode(json.dumps({
            "clusters": [{"name": "c", "cluster": {}}], "users": [{"name": "u", "user": {"client-key-data": "of-its-admin"}}]}).encode()).decode()}})
    host = NS(core=core, apps=Calls(log, read_namespaced_deployment=dep), net=Calls(log), rbac=Calls(log), api=None, context="prod",
              batch=Calls(log, create_namespaced_job=lambda ns, body: {"metadata": {"name": body["metadata"]["name"], "uid": "u-1"}}))
    inside = Calls(log, create_namespaced_pod=lambda ns, body, dry_run=None: Said(422, "a sandbox has no storage from outside"),
                   list_namespace={"items": [{}]}, create_namespaced_service_account_token={"status": {"token": "only-the-copy"}})
    own = {"items": [{"metadata": {"name": SID}}]}
    host.apps.answers.update(list_namespaced_stateful_set={"items": []}, list_namespaced_deployment=own)  # as its chart does without a disk
    core.answers["list_namespaced_service"] = lambda ns, label_selector=None: own if label_selector else {"items": []}
    ran = []

    def run(args, **kw):
        ran.append(args)
        if "-f" in args:
            import yaml

            ran.append(yaml.safe_load(open(args[args.index("-f") + 1], encoding="utf-8")))
        return subprocess.CompletedProcess(args, 0, "vcluster version 0.38.1", "")

    monkeypatch.setattr(S, "store_dir", lambda: tmp_path)
    monkeypatch.setattr(S, "new_id", lambda: SID)
    monkeypatch.setattr(C, "Host", lambda context=None, quiet=False: log.append(("Host", (context,), {})) or host)
    monkeypatch.setattr(C, "_inner", lambda path: (inside, inside))
    monkeypatch.setattr(C, "_forward", lambda rec, context: rec.update(pid=1, pid_born="x"))
    monkeypatch.setattr(C, "_wait_port", lambda *a: True)
    monkeypatch.setattr(C, "check_walls", lambda *a: (True, []))
    monkeypatch.setattr(C, "_journal", lambda *a, **k: None)
    monkeypatch.setattr(C.programs, "find", lambda name, path=None: f"/bin/{name}")
    monkeypatch.setattr(C.subprocess, "run", run)
    from backend.harness import kube
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "ca-1")
    from kubernetes import client
    monkeypatch.setattr(client, "AdmissionregistrationV1Api", lambda api: inside)
    monkeypatch.setattr(client, "RbacAuthorizationV1Api", lambda api: inside)
    return NS(host=host, core=core, inside=inside, log=log, ran=ran, dep=dep, dir=tmp_path, at=at)


def named(log, name):
    return [(args, kw) for n, args, kw in log if n == name]


def up(**kw):
    return C.up("shop", "web", 7200, [], False, kw.get("no_walls", False), progress=lambda m: None)


def test_nothing_runs_before_the_walls_the_limits_and_the_clock_are_there(cluster):
    rec = up()
    order = [n for n, _, _ in cluster.log]
    first = order.index("create_namespaced_job")
    assert order.index("create_namespace") < order.index("create_namespaced_network_policy") < first
    assert order.index("create_namespaced_resource_quota") < first and rec["status"] == "ready" and rec["ends_by_itself"] is True
    made = next(a for a in cluster.ran if isinstance(a, list) and "create" in a)
    assert made[1:6] == ["create", SID, "-n", SPACE, "--connect=false"] and made[-2:] == ["--context", "prod"]
    assert cluster.ran[cluster.ran.index(made) + 1] == S.settings((0, 38, 1), ["pull-regcred"])
    owners = [a[2]["metadata"]["ownerReferences"][0] for n, a, _ in cluster.log if n in ("patch_namespaced_deployment", "patch_namespaced_service")]
    assert len(owners) == 2 and all(o["name"] == f"{SID}-clock" and o["uid"] == "u-1" for o in owners)
    clock = named(cluster.log, "create_namespaced_job")[0][0][1]
    assert clock["spec"]["parallelism"] == 0 and clock["spec"]["ttlSecondsAfterFinished"] == 0 and 7100 < clock["spec"]["activeDeadlineSeconds"] <= 7200
    assert [a[0][1]["metadata"]["name"] for a in named(cluster.log, "create_namespaced_service_account")] == ["web", "sniffdog-sandbox"]
    kept = (cluster.dir / f"{SID}.kubeconfig").read_text(encoding="utf-8")
    assert "only-the-copy" in kept and "of-its-admin" not in kept + json.dumps(S.load(SID))
    login = next(b for (ns, b), _ in named(cluster.log, "create_namespaced_secret") if ns == SPACE)
    assert login["metadata"]["name"] == "pull-regcred" and login["metadata"]["ownerReferences"][0]["name"] == f"{SID}-clock"


def test_a_clock_that_could_not_take_everything_over_is_not_promised(cluster):
    cluster.host.apps.answers["patch_namespaced_deployment"] = Said(403)
    assert up()["ends_by_itself"] is False


def test_a_workload_the_security_level_turns_down_leaves_nothing_behind(cluster):
    cluster.core.answers["create_namespaced_pod"] = Said(403, BASELINE)
    cluster.core.answers["read_namespace"] = Said(404)
    with pytest.raises(C.SandboxError, match='this workload cannot be walled in: violates PodSecurity "baseline:latest"'):
        up()
    assert not any(isinstance(a, list) and "create" in a for a in cluster.ran)  # no virtual cluster was made
    assert named(cluster.log, "delete_namespace") and S.all_records() == []


def test_a_cluster_that_does_not_enforce_security_levels_gets_no_sandbox(cluster):
    cluster.core.answers.update(create_namespaced_pod={}, read_namespace=Said(404))
    with pytest.raises(C.SandboxError, match="could use the folders of its machine .this cluster does not enforce Pod Security levels.. Nothing was copied"):
        up()


def test_a_virtual_cluster_without_the_storage_rule_gets_no_copy(cluster):
    cluster.inside.answers["create_namespaced_pod"] = {}  # it lets a pod with a file server in
    cluster.core.answers["read_namespace"] = Said(404)
    with pytest.raises(C.SandboxError, match="could use network storage from outside"):
        up()
    assert not named(cluster.log, "create_namespaced_deployment")


# ── taking one down ─────────────────────────────────────────────────

@pytest.fixture
def one(cluster):
    cluster.at[0] = 1000.0
    rec = {"id": SID, "status": "ready", "host_context": "prod", "cluster": "ca-1", "created": 0, "expires": 10**10,
           "source": {"namespace": "shop", "deployment": "web"}}
    S.save(rec)
    cluster.rec = rec
    return cluster


STUCK = {"metadata": {"name": SPACE, "deletionTimestamp": "x"}, "status": {"phase": "Terminating", "conditions": [
    {"type": "NamespaceContentRemaining", "status": "True", "message": "Some resources are remaining: pods. has 1 resource instances"},
    {"type": "NamespaceDeletionDiscoveryFailure", "status": "False", "message": "All resources successfully discovered"}]}}


def test_a_namespace_that_hangs_keeps_its_record_until_it_is_gone(one):
    one.core.answers["read_namespace"] = STUCK
    said = C.teardown(one.rec)
    assert said == [f"could not see namespace {SPACE} go yet: Kubernetes is still removing it (Some resources are remaining: pods. has 1 "
                    "resource instances). `sniffdog sandbox` looks again and says when it is gone"]
    assert S.load(SID)["status"] == "removing" and one.at[0] >= 1060
    deletes = len([a for a in one.ran if "delete" in a])
    one.core.answers.update(read_namespace=Said(404), delete_namespace=Said(404))
    assert C.teardown(S.load(SID), wait=0) == [f"namespace {SPACE} was already gone"] and S.load(SID) is None
    assert len([a for a in one.ran if "delete" in a]) == deletes  # vcluster is not asked a second time


def test_it_is_removed_from_the_cluster_it_was_made_in_and_no_other(one, monkeypatch):
    from backend.harness import kube

    one.core.answers["read_namespace"] = Said(404)
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "ca-other")
    said = C.teardown(one.rec)
    assert said[0].startswith(f"could not remove sandbox {SID}: sandbox {SID} is in another cluster than the one that is called prod now")
    assert not named(one.log, "delete_namespace") and S.load(SID)
    monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: "ca-1")
    assert C.teardown(one.rec) == [f"removed namespace {SPACE}"] and S.load(SID) is None
    assert named(one.log, "Host")[-1] == (("prod",), {})  # not whichever cluster is current
    assert named(one.log, "delete_cluster_role")[0][0] == ("vc-sbx-ab3k-v-sniffdog-sbx-ab3k",)  # an older sandbox left one


def test_sandboxes_of_a_laptop_that_is_gone_are_removed_when_their_time_is_up(one):
    def space(sid, ends, **more):
        return {"metadata": {"name": f"sniffdog-{sid}", "labels": {S.SANDBOX_LABEL: sid}, "annotations": {S.EXPIRES: S._iso(ends)}, **more}}

    one.core.answers["list_namespace"] = {"items": [
        space("sbx-old2", 500), space("sbx-new3", 5000), space(SID, 500), space("sbx-goi4", 500, deletionTimestamp="x"),
        {"metadata": {"name": "production", "labels": {S.SANDBOX_LABEL: "sbx-bad5"}, "annotations": {S.EXPIRES: S._iso(1)}}}]}
    assert C._expired_of_others(one.host) == ["sbx-old2"]
    assert [a[0][0] for a in named(one.log, "delete_namespace")] == ["sniffdog-sbx-old2"]


def test_a_cluster_that_is_gone_does_not_stand_in_the_way_for_ever(one, monkeypatch, capsys):
    from rich.console import Console

    monkeypatch.setattr(C, "_console", lambda: Console(width=300))

    def gone(context=None, quiet=False):
        raise RuntimeError("Invalid kube-config file. Expected object with name prod in contexts")

    monkeypatch.setattr(C, "Host", gone)
    one.rec["expires"] = 1000.0
    S.save(one.rec)
    one.at[0] = 1000.0 + 86400
    C._expire_quietly()
    assert "could not reach prod to remove sandbox sbx-ab3k" in capsys.readouterr().out and S.load(SID)
    one.at[0] = 1000.0 + 8 * 86400
    C._expire_quietly()
    assert f"if that cluster still exists, delete its namespace {SPACE}" in capsys.readouterr().out and S.load(SID) is None


# ── a process is only ended when it is ours ─────────────────────────

def test_only_the_very_process_that_was_started_is_ended():
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        born = C._born(sleeper.pid)
        assert born and C._born(2**22 + 12345) == ""
        for wrong in ({"pid": sleeper.pid}, {"pid": sleeper.pid, "pid_born": "yesterday kubectl port-forward"}):  # its number went to another
            assert not C._forwards(wrong)
            C._stop_forward(wrong)
        time.sleep(0.3)
        assert sleeper.poll() is None
        C._stop_forward({"pid": sleeper.pid, "pid_born": born})
        assert sleeper.wait(10) is not None and C._born(sleeper.pid) == ""
    finally:
        sleeper.kill()
