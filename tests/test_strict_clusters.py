"""Test copies in a company's cluster: its rules, quotas, size limits, security levels and autoscalers.

What the API server says here is what Kubernetes 1.38 and 1.31 really said, word for word (tests/control_plane/check_copies.py)."""

import asyncio
import json

import pytest
from kubernetes.client.exceptions import ApiException

from backend.harness import Outcome
from backend.harness import copies as C
from backend.harness.causal import TWO_ARM, CausalConfig, clone_blockers
from backend.harness.contract import Action, ActionKind, Comparator, ContainerPatch, Expectation, FixContract
from backend.harness.executors import ARM_LABEL, K8sDeploymentExecutor
from backend.harness.collab import Workspace
from backend.harness.referee import Referee, Refused, Submission, verdict_view
from backend.harness.workload import pods_of, pods_version

from .harness_helpers import FakeClock, contract
from .kube_fakes import deployment, shop
from .test_causal_canary import add, rig

SECURITY = ('violates PodSecurity "restricted:latest": allowPrivilegeEscalation != false (container "app" must set '
            'securityContext.allowPrivilegeEscalation=false)')
QUOTA = "exceeded quota: compute, requested: limits.memory=256Mi, used: limits.memory=512Mi, limited: limits.memory=700Mi"
LIMIT = "maximum memory usage per Container is 512Mi, but limit is 1Gi"


def run(coro):
    return asyncio.run(coro)


def says(status, message, reason="Forbidden"):
    exc = ApiException(status=status, reason=reason)
    exc.body = json.dumps({"kind": "Status", "status": "Failure", "message": message, "code": status})
    return exc


# ── what a cluster says, in words for a person ──────────────────────

@pytest.mark.parametrize("exc, words", [
    (says(403, f'pods "checkout-sdt1-flgh9" is forbidden: {QUOTA}'), QUOTA),
    (says(403, f'pods "checkout-sdt1-c7kns" is forbidden: {LIMIT}'), LIMIT),
    (says(403, f'pods "checkout-sdt1-c7kns" is forbidden: {SECURITY}'), SECURITY),
    (says(422, "deployments.apps \"checkout\" is forbidden: ValidatingAdmissionPolicy 'owner-label' with binding 'owner-label' denied "
               "request: every Deployment needs an owner label", "Unprocessable Entity"),
     "every Deployment needs an owner label (policy owner-label)"),
    (says(400, "admission webhook \"validate.kyverno.svc-fail\" denied the request: \n\nresource Deployment/shop/x was blocked due to the "
               "following policies\n\nrequire-owner:\n  check-owner: 'validation error: label owner is required'", "Bad Request"),
     "resource Deployment/shop/x was blocked due to the following policies require-owner: check-owner: 'validation error: label owner "
     "is required' (says validate.kyverno.svc-fail)"),
    (says(403, 'pods "checkout-sdt1-" is forbidden: no PriorityClass with name gone was found'), "no PriorityClass with name gone was found"),
])
def test_a_rule_is_told_in_its_own_words(exc, words):
    assert C.refused(exc) == words


@pytest.mark.parametrize("exc", [
    says(403, 'deployments.apps is forbidden: User "eve" cannot create resource "deployments" in API group "apps" in the namespace "plain"'),
    says(500, 'Internal error occurred: failed calling webhook "down.example.com": failed to call webhook: Post "https://127.0.0.1:9999/x": '
              "dial tcp 127.0.0.1:9999: connect: connection refused", "Internal Server Error"),
    says(400, 'admission webhook "old.example.com" does not support dry run', "Bad Request"),
    says(404, 'namespaces "shop" not found', "Not Found"), ConnectionError("no route to host"),
])
def test_no_right_to_ask_or_a_server_in_trouble_is_not_a_rule(exc):
    assert C.refused(exc) == ""


# ── what a copy wears ───────────────────────────────────────────────

LABELS = {"app": "checkout", "owner": "payments", "cost-center": "12", "app.kubernetes.io/name": "checkout", "app.kubernetes.io/instance": "shop",
          "app.kubernetes.io/managed-by": "Helm", "helm.sh/chart": "checkout-1.2", "argocd.argoproj.io/instance": "shop",
          "kustomize.toolkit.fluxcd.io/name": "shop"}
NOTES = {"team.example.com/oncall": "payments", "argocd.argoproj.io/tracking-id": "shop:apps/Deployment:shop/checkout",
         "deployment.kubernetes.io/revision": "3", "kubectl.kubernetes.io/last-applied-configuration": "{}", "meta.helm.sh/release-name": "shop"}


def test_the_labels_a_company_asks_for_are_kept_and_those_deploy_tools_read_are_not():
    assert C.clothes({"metadata": {"labels": LABELS, "annotations": NOTES}}) == {
        "labels": {"app": "checkout", "owner": "payments", "cost-center": "12", "app.kubernetes.io/name": "checkout"},
        "annotations": {"team.example.com/oncall": "payments"}}


def limited(cluster):
    """The same shop with 2 GiB for each pod asked for, so that sizes mean something."""
    dep = cluster.objects[("deployment", "shop", "checkout")]
    dep["spec"]["template"]["spec"]["containers"][0]["resources"] = {"limits": {"memory": "256Mi", "cpu": "200m"}, "requests": {"cpu": "100m"}}
    return dep


def fix(cid="fc_abc123", patch=None):
    return FixContract(
        id=cid, incident_id="p1", entity_id="k8s/shop/checkout", failure_type="oom", hypothesis="it runs out of memory", source="agent",
        actions=[Action(kind=ActionKind.PATCH_CONTAINER, target="checkout", namespace="shop", container_patch=patch or ContainerPatch(
            container="app", resources={"limits": {"memory": "1Gi"}}))],
        expectations=[Expectation(metric="memory_usage", comparator=Comparator.DROP_PCT, value=15, within_seconds=300)])


@pytest.fixture
def cluster():
    c = shop()
    dep = limited(c)
    dep["metadata"].update(labels=dict(LABELS), annotations=dict(NOTES))
    return c


def executor(cluster):
    return K8sDeploymentExecutor(cluster.apps, cluster.core, cluster.networking, cluster.discovery, cluster.batch)


def arms(cluster, c=None, *, really=False):
    ex, c = executor(cluster), c or fix()
    snaps = {str(i): run(ex.snapshot(a)) for i, a in enumerate(c.actions)}
    if really:
        return ex, run(ex.create_arms(c, snaps, TWO_ARM, replicas=2))
    return ex, run(ex.let_in(c, snaps, TWO_ARM))


def copies_made(cluster):
    return [o for (kind, _, name), o in cluster.objects.items() if kind == "deployment" and name != "checkout"]


def test_without_rules_a_copy_goes_bare(cluster):
    _, made = arms(cluster, really=True)
    assert [set(o["metadata"]["labels"]) for o in copies_made(cluster)] == [
        {ARM_LABEL, "sniffdog.io/contract", "app.kubernetes.io/managed-by"}] * 2
    assert made["stood"] == 2


def test_a_rule_that_asks_for_an_owner_gets_one_and_deploy_tools_still_find_nothing(cluster):
    def admit(kind, o):
        if kind == "deployment" and "owner" not in o["metadata"]["labels"]:
            raise says(422, "deployments.apps \"x\" is forbidden: ValidatingAdmissionPolicy 'owner' with binding 'owner' denied request: "
                            "every Deployment needs an owner label", "Unprocessable Entity")

    def also_jobs(kind, o):
        if kind == "job" and "owner" not in o["metadata"]["labels"]:
            raise says(403, 'admission webhook "o.example.com" denied the request: every Job needs an owner label')
        admit(kind, o)

    cluster.admit = also_jobs
    assert arms(cluster)[1].ok
    c = fix()
    ex = executor(cluster)
    made = run(ex.create_arms(c, {"0": run(ex.snapshot(c.actions[0]))}, TWO_ARM, replicas=2, lifetime=900))
    assert made["timer"]  # the clock that removes them if this machine is gone wears it too
    for o in copies_made(cluster):
        assert o["metadata"]["labels"]["owner"] == "payments" and o["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "sniffdog"
        assert not {"app.kubernetes.io/instance", "argocd.argoproj.io/instance", "helm.sh/chart"} & set(o["metadata"]["labels"])
        assert "argocd.argoproj.io/tracking-id" not in o["metadata"]["annotations"]


def test_whatever_turns_a_copy_down_it_never_gets_its_originals_priority(cluster):
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["priorityClassName"] = "business-critical"
    offered = []

    def admit(kind, o):
        offered.append((kind, o["metadata"].get("labels", {}).get("owner"), o["spec"].get("template", {}).get("spec", o["spec"]).get(
            "priorityClassName")))
        if kind == "deployment":
            raise says(403, why)

    cluster.admit = admit
    why = 'admission webhook "p.example.com" denied the request: a priorityClassName is required'
    said = arms(cluster)[1]
    assert not said.ok and "a priorityClassName is required" in said.words
    assert offered == [("deployment", None, None), ("deployment", "payments", None)] * 2
    offered.clear()
    why = 'deployments.apps "x" is forbidden: exceeded quota: compute, requested: count/deployments.apps=1, used: 9, limited: 9'
    assert "there is no room for a copy" in arms(cluster)[1].words
    assert offered == [("deployment", None, None)] * 2  # other labels make no room, so nothing else is tried


def test_a_rule_no_copy_can_meet_is_told_and_nothing_is_made(cluster):
    def admit(kind, o):
        if kind == "deployment":
            raise says(400, 'admission webhook "names.example.com" denied the request: names end in -v1', "Bad Request")

    cluster.admit = admit
    said = arms(cluster)[1]
    assert not said.ok and not said.change
    assert said.words == "the cluster lets no copy of it in: names end in -v1 (says names.example.com)"


# ── pods are looked at before anybody is asked ──────────────────────

def test_a_size_that_is_not_allowed_there_is_the_changes_own_trouble(cluster):
    def admit(kind, o):
        if kind == "pod" and o["spec"]["containers"][0]["resources"]["limits"]["memory"] == "1Gi":
            raise says(403, f'pods "{o["metadata"]["generateName"]}x" is forbidden: {LIMIT}')

    cluster.admit = admit
    said = arms(cluster)[1]
    assert not said.ok and said.change and said.words == LIMIT
    shown = next(o for _, _, o in cluster.dry_runs if o.get("kind") == "Pod")
    assert shown["metadata"]["ownerReferences"][0]["controller"] is True  # some clusters let no pod in that nobody owns
    assert copies_made(cluster) == []


def test_a_level_that_no_pod_of_it_meets_is_not_the_changes_trouble(cluster):
    cluster.admit = lambda kind, o: (_ for _ in ()).throw(says(403, f'pods "x" is forbidden: {SECURITY}')) if kind == "pod" else None
    said = arms(cluster)[1]
    assert not said.ok and not said.change and not said.replace
    assert said.words.startswith("a pod of shop/checkout that stops now does not come back, because the cluster lets no new one in: "
                                 "violates PodSecurity")


def test_a_full_quota_is_a_matter_of_room(cluster):
    cluster.admit = lambda kind, o: (_ for _ in ()).throw(says(403, f'pods "x" is forbidden: {QUOTA}')) if kind == "pod" else None
    said = arms(cluster)[1]
    assert not said.ok and not said.change and said.words.startswith("there is no room for a copy: exceeded quota: compute")


def test_whoever_may_not_make_pods_themselves_can_still_test(cluster):
    cluster.admit = lambda kind, o: (_ for _ in ()).throw(says(403, 'pods is forbidden: User "sam" cannot create resource "pods" in API '
                                                                    'group "" in the namespace "shop"')) if kind == "pod" else None
    assert arms(cluster)[1].ok


# ── room ────────────────────────────────────────────────────────────

def quota(hard, used, name="compute", **spec):
    return {"metadata": {"name": name}, "spec": {"hard": hard, **spec}, "status": {"hard": hard, "used": used}}


def pod(memory="256Mi", **more):
    return {"spec": {"containers": [{"name": "app", "resources": {"limits": {"memory": memory, "cpu": "200m"}, "requests": {"cpu": "100m"}}}],
                     **more}}


def test_the_narrowest_quota_decides_how_many_copies_fit():
    both = [pod("1Gi"), pod("256Mi")]  # the unchanged one comes last
    assert C.room([], both) == (None, "")
    assert C.room([quota({"pods": "20"}, {"pods": "15"})], both)[0] == 2  # four copies, and one place stays free
    assert C.room([quota({"pods": "20"}, {"pods": "18"})], both)[0] == 0  # the workload could not replace a pod meanwhile
    fits, why = C.room([quota({"pods": "20", "limits.memory": "4Gi"}, {"pods": "2", "limits.memory": "1Gi"})], both)
    assert fits == 2 and why == ("the quota compute has 3Gi of 4Gi limits.memory left, a copy with the change and one without take 1.25Gi, "
                                 "and 256Mi stays free for a pod of its own")
    # what is not asked for is asked for as much as is allowed; an init container counts when it is the biggest
    assert C.room([quota({"requests.memory": "1Gi"}, {"requests.memory": "0"})], [pod()])[0] == 3
    assert C.room([quota({"limits.memory": "2Gi"}, {})], [pod(initContainers=[{"name": "i", "resources": {"limits": {"memory": "512Mi"}}}])])[0] == 3
    # a side is one Deployment, however many copies it has
    assert C.room([quota({"count/deployments.apps": "9"}, {"count/deployments.apps": "7"})], both)[0] is None
    fits, why = C.room([quota({"count/deployments.apps": "9"}, {"count/deployments.apps": "8"})], both)
    assert fits == 0 and why.endswith("has 1 of 9 count/deployments.apps left, a copy with the change and one without take 2")
    # counts of other things, and quotas for jobs or for another priority, say nothing about it
    assert C.room([quota({"count/secrets": "1"}, {"count/secrets": "1"})], both)[0] is None
    assert C.room([quota({"pods": "1"}, {"pods": "1"}, scopes=["Terminating"])], both)[0] is None


def test_fewer_copies_where_there_is_room_for_fewer(cluster):
    h, _, mem, _ = rig("real_fix", causal=CausalConfig(replicas=4))
    h.executor = executor(cluster)
    cluster.add("resourcequota", quota({"limits.memory": "3.5Gi"}, {"limits.memory": "512Mi"}))
    plan = run(h.plan_copies(add(mem, fix("fc_room11"))))
    assert plan["copies"] == 2 and plan["narrow"].startswith("the quota compute has 3Gi of 3.5Gi limits.memory left")
    cluster.objects[("resourcequota", "shop", "compute")]["status"]["used"]["limits.memory"] = "0"
    plan = run(h.plan_copies(add(mem, fix("fc_room22"))))
    assert plan["copies"] == 2  # 3.5Gi without 256Mi for itself, by 1.25Gi
    del cluster.objects[("resourcequota", "shop", "compute")]
    plan = run(h.plan_copies(add(mem, fix("fc_room33"))))
    assert (plan["copies"], plan["running"], plan["share"]) == (4, 2, 0.4) and "narrow" not in plan


# ── nobody else pays for a test ─────────────────────────────────────

def test_a_copy_never_pushes_other_pods_out_and_still_counts_as_what_is_shipped(cluster):
    dep = cluster.objects[("deployment", "shop", "checkout")]
    dep["spec"]["template"]["spec"]["priorityClassName"] = "business-critical"
    ex, made = arms(cluster, really=True)
    assert all("priorityClassName" not in o["spec"]["template"]["spec"] for o in copies_made(cluster))
    c = fix()
    shipped = ex.changed_template(c, {"0": run(ex.snapshot(c.actions[0]))}, dep["spec"]["template"])
    assert made["tested"] == pods_version(pods_of(shipped))


# ── a workload that must not run twice, or changes what it shares ───

SERVICE = [{"metadata": {"name": "checkout"}, "spec": {"selector": {"app": "checkout"}, "ports": [{"port": 80}]}}]


def test_a_workload_that_must_not_run_twice_is_not_copied():
    dep = deployment()
    assert clone_blockers(dep, SERVICE) == []
    dep["spec"]["strategy"] = {"type": "Recreate"}
    assert "its strategy is Recreate" in clone_blockers(dep, SERVICE)[0]
    dep["metadata"]["annotations"]["sniffdog.io/clone-safe"] = "true"
    assert clone_blockers(dep, SERVICE) == []
    assert "'operator'" in clone_blockers(deployment(name="mail-operator", labels={"app": "checkout"}), SERVICE)[0]


@pytest.mark.parametrize("volume, mount, words", [
    ({"hostPath": {"path": "/var/lib/pg"}}, {}, "it writes to the folder /var/lib/pg of its node, which a clone would share"),
    ({"nfs": {"server": "10.0.0.9", "path": "/pg"}}, {}, "it writes to nfs storage (10.0.0.9:/pg)"),
    ({"csi": {"driver": "smb.csi.k8s.io"}}, {}, "it writes to csi storage (smb.csi.k8s.io)"),
    ({"azureFile": {"shareName": "data"}}, {}, "it writes to azureFile storage"),
    ({"hostPath": {"path": "/etc/ssl/certs"}}, {"readOnly": True}, ""),
    ({"csi": {"driver": "secrets-store.csi.k8s.io", "readOnly": True}}, {}, ""),
    ({"emptyDir": {}}, {}, ""), ({"ephemeral": {"volumeClaimTemplate": {}}}, {}, ""), ({"projected": {"sources": []}}, {}, ""),
])
def test_storage_that_all_pods_share_is_not_given_to_a_copy_as_well(volume, mount, words):
    dep = deployment(volumes=[{"name": "data", **volume}])
    dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"] = [{"name": "data", "mountPath": "/data", **mount}]
    dep["metadata"]["annotations"]["sniffdog.io/clone-safe"] = "true"  # nobody can vouch for that
    assert words in "; ".join(clone_blockers(dep, SERVICE)) and bool(clone_blockers(dep, SERVICE)) == bool(words)


MIGRATE = [{"name": "db-migrate", "image": "shop/checkout:2.0", "command": ["bin/rails", "db:migrate"]}]


@pytest.mark.parametrize("pod, who", [
    ({"initContainers": MIGRATE, "containers": [{"name": "app"}]}, "db-migrate"),
    ({"containers": [{"name": "app", "command": ["sh", "-c", "python manage.py migrate && gunicorn shop.wsgi"]}]}, "app"),
    ({"containers": [{"name": "app", "args": ["alembic", "upgrade", "head"]}]}, "app"),
    ({"initContainers": [{"name": "setup", "args": ["prisma", "db", "push"]}], "containers": [{"name": "app"}]}, "setup"),
    ({"containers": [{"name": "app", "env": [{"name": "RUN_MIGRATIONS", "value": "true"}]}]}, "app"),
    ({"containers": [{"name": "app", "env": [{"name": "SPRING_FLYWAY_ENABLED", "value": "true"}]}]}, "app"),
    ({"containers": [{"name": "app", "args": ["serve", "--no-migrate"], "env": [{"name": "RUN_MIGRATIONS", "value": "false"}]}]}, ""),
    ({"containers": [{"name": "app", "args": ["--region", "immigration-eu"], "env": [{"name": "MODE", "value": "true"}]}]}, ""),
])
def test_a_container_that_changes_a_database_is_seen(pod, who):
    assert C.changes_a_database(pod) == who


def test_a_new_version_that_migrates_does_not_run_beside_production(cluster):
    dep = cluster.objects[("deployment", "shop", "checkout")]
    dep["spec"]["template"]["spec"]["initContainers"] = [dict(MIGRATE[0])]
    new = fix(patch=ContainerPatch(container="app", image="shop/checkout:3.0"))
    said = arms(cluster, new)[1]
    assert not said.ok and "its container db-migrate changes a database when a pod starts" in said.words
    assert arms(cluster)[1].ok  # the same version does what every restart of it does
    dep["metadata"]["annotations"]["sniffdog.io/clone-safe"] = "true"
    assert arms(cluster, new)[1].ok


# ── why a copy does not start ───────────────────────────────────────

def status(**kw):
    return {"metadata": {"name": "checkout-sdt1-abc-x"}, "status": kw}


def waiting(reason, message="", last=None, restarts=0):
    return status(containerStatuses=[{"name": "app", "restartCount": restarts, "state": {"waiting": {"reason": reason, "message": message}},
                                      **({"lastState": {"terminated": last}} if last else {})}])


FULL = {"type": "PodScheduled", "status": "False", "reason": "Unschedulable",
        "message": "0/3 nodes are available: 3 Insufficient memory. preemption: 0/3 nodes are available: 3 No preemption victims found."}
RUNS = {"name": "app", "ready": False, "state": {"running": {"startedAt": "2026-12-23T18:00:00Z"}}}


@pytest.mark.parametrize("conditions, pods, events, words, own, stuck, final", [
    ([{"type": "ReplicaFailure", "status": "True", "message": f'pods "a" is forbidden: {QUOTA}'}], [], [], f"lets no pod of it in: {QUOTA}",
     False, False, False),
    ([{"type": "ReplicaFailure", "status": "True", "message": f'pods "a" is forbidden: {LIMIT}'}], [], [], f"lets no pod of it in: {LIMIT}",
     True, True, True),
    ([], [status(conditions=[FULL])], [], "no room on the nodes: 0/3 nodes are available: 3 Insufficient memory", False, False, False),
    ([], [status(conditions=[{**FULL, "reason": "SchedulingGated", "message": "Scheduling is blocked due to non-empty scheduling gates"}])], [],
     "it has no node yet: Scheduling is blocked due to non-empty scheduling gates", False, False, False),
    ([], [waiting("ImagePullBackOff", "Back-off pulling image")], [], "ImagePullBackOff (Back-off pulling image)", False, True, False),
    ([], [waiting("ImagePullBackOff", "Back-off pulling image")], [{"reason": "Failed", "involvedObject": {"name": "checkout-sdt1-abc-x"},
     "message": 'Failed to pull image "shop/checkout:3": rpc error: code = NotFound desc = docker.io/shop/checkout:3: not found'}],
     "docker.io/shop/checkout:3: not found", True, True, False),
    ([], [waiting("ErrImagePull", "toomanyrequests: You have reached your pull rate limit")], [], "toomanyrequests", False, True, False),
    ([], [waiting("ErrImagePull", "failed to do request: Head https://registry.example.com: dial tcp: i/o timeout")], [], "i/o timeout", False,
     True, False),
    ([], [waiting("ErrImagePull", "pull access denied, repository does not exist or may require authorization")], [], "may require", False, True,
     False),
    ([], [waiting("InvalidImageName")], [], "InvalidImageName", True, True, True),
    ([], [waiting("CreateContainerConfigError", 'secret "db" not found')], [], 'CreateContainerConfigError (secret "db" not found)', True, True, False),
    ([], [waiting("CrashLoopBackOff", last={"exitCode": 1}, restarts=3)], [], "CrashLoopBackOff: container app keeps crashing, it ended with exit "
     "code 1", True, True, False),
    ([], [waiting("CrashLoopBackOff", last={"exitCode": 137, "reason": "OOMKilled"}, restarts=3)], [], "killed for using too much memory", True,
     True, False),
    ([], [status(initContainerStatuses=[{"name": "wait", "restartCount": 0, "state": {"terminated": {"exitCode": 2}}}])], [],
     "init container wait failed, it ended with exit code 2", True, True, False),
    ([], [status(containerStatuses=[RUNS])], [{"reason": "Unhealthy", "involvedObject": {"name": "checkout-sdt1-abc-x"}, "message":
     "Readiness probe failed: HTTP probe failed with statuscode: 503"}], "it runs, but does not become ready: Readiness probe failed: HTTP "
     "probe failed with statuscode: 503", True, False, False),
    ([], [status(conditions=[{"type": "target-health.elbv2.k8s.aws/x", "status": "False"}], containerStatuses=[{**RUNS, "ready": True}])], [],
     "it runs, but is still waiting for target-health.elbv2.k8s.aws/x", False, False, False),
    ([], [waiting("ContainerCreating")], [{"reason": "FailedMount", "involvedObject": {"name": "checkout-sdt1-abc-x"}, "message":
     'MountVolume.SetUp failed for volume "tls": secret "tls" not found'}], "it can't be set up on its node: MountVolume.SetUp failed", False,
     False, False),
])
def test_why_a_copy_is_not_ready(conditions, pods, events, words, own, stuck, final):
    found = C.why_not_started({"status": {"conditions": conditions}}, pods, events)
    assert words in found.words and (found.own, found.stuck, found.final) == (own, stuck, final)


def test_a_copy_that_only_needs_a_moment_is_in_no_trouble():
    assert C.why_not_started({}, [], []) is None
    assert C.why_not_started({}, [waiting("ContainerCreating")], []) is None
    assert C.why_not_started({}, [waiting("PodInitializing")], []) is None


# ── and what that means for the test ────────────────────────────────

CRASHES = C.Trouble("CrashLoopBackOff: container app keeps crashing, it ended with exit code 1", own=True, stuck=True)
NO_ROOM = C.Trouble("no room on the nodes: 0/3 nodes are available: 3 Insufficient memory", own=False)
NOT_READY = C.Trouble("it runs, but does not become ready", own=True)


def played(up, troubles, cid="fc_never1"):
    h, ex, mem, _ = rig("real_fix")

    async def ready(arms, every=True):
        return all(up.values())

    async def arms_up(arms):
        return up

    async def arm_troubles(arms):
        return troubles

    ex.arms_ready, ex.arms_up, ex.arm_troubles = ready, arms_up, arm_troubles
    c = add(mem, contract(cid=cid, within=300))
    report = run(h.execute(c.id, approved_by="alice"))
    assert ex.arms == {} and ex.applied == []  # the copies are gone, and production was never touched
    return report, h, mem.get_attempt(c.id)


def test_a_fix_whose_copy_cant_start_is_not_proven_and_nobody_waits_five_minutes():
    report, h, attempt = played({"treatment": 0, "control": 1}, {"treatment": CRASHES, "control": None})
    assert report.outcome is Outcome.REFUTED and h._clock() < 200
    assert ("the copy with the fix never started: CrashLoopBackOff: container app keeps crashing, it ended with exit code 1, while the "
            "unchanged one did") in report.detail
    view = verdict_view({"id": "sub_1", "agent": "a", "status": "refuted", "verification": "causal", "deployment": "checkout",
                         "contract_id": attempt.contract.id}, attempt)
    assert view["sentence"] == ("Not proven: the copy with the fix never started: CrashLoopBackOff: container app keeps crashing, it ended with "
                                "exit code 1, while the unchanged one did. Your deployment was not changed.")


def test_a_registry_that_is_down_is_no_verdict_on_the_fix():
    limited = C.why_not_started({}, [waiting("ImagePullBackOff", "toomanyrequests: You have reached your pull rate limit")], [])
    report, _, _ = played({"treatment": 0, "control": 1}, {"treatment": limited, "control": None})
    assert report.outcome is Outcome.INCONCLUSIVE and "the copy with the fix did not start: ImagePullBackOff (toomanyrequests" in report.detail


def test_a_slow_start_gets_its_time():
    report, h, _ = played({"treatment": 0, "control": 1}, {"treatment": NOT_READY, "control": None})
    assert report.outcome is Outcome.REFUTED and h._clock() > 300 and "the copy with the fix never became ready: it runs" in report.detail


@pytest.mark.parametrize("up, troubles, words", [
    ({"treatment": 0, "control": 0}, {"treatment": NO_ROOM, "control": NO_ROOM}, "no copy could start: no room on the nodes"),
    ({"treatment": 0, "control": 1}, {"treatment": NO_ROOM, "control": None}, "the copy with the fix did not start: no room on the nodes"),
    ({"treatment": 1, "control": 0}, {"treatment": None, "control": NO_ROOM}, "the unchanged copy did not start: no room on the nodes"),
    ({"treatment": 1, "control": 0}, {"treatment": None, "control": CRASHES}, "claim the metric health"),
    ({"treatment": 0, "control": 0}, {"treatment": CRASHES, "control": CRASHES}, "no copy could start: CrashLoopBackOff"),
    ({"treatment": 0, "control": 0}, {}, "Kubernetes does not say why"),
])
def test_what_lies_in_the_cluster_says_nothing_about_the_fix(up, troubles, words):
    report, _, _ = played(up, troubles)
    assert report.outcome is Outcome.INCONCLUSIVE and words in report.detail


def test_a_fix_judged_on_health_is_not_blamed_for_a_full_cluster_either():
    from .test_resolved import FixMemory, broken, harness, patch
    from .test_resolved import contract as on_health

    def full(pods):
        for p in pods:
            if p["metadata"]["labels"].get(ARM_LABEL) == "treatment":
                p["status"] = {"phase": "Pending", "conditions": [FULL]}

    cluster, mem = broken(), FixMemory()
    cluster.tick = full
    c = on_health(mem, patch(image="shop/checkout:2.1"), source="agent")
    report = run(harness(cluster, mem).execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.INCONCLUSIVE and "the copy with the fix did not start: no room on the nodes" in report.detail


def test_a_refusal_for_good_ends_the_test_at_once():
    no = C.Trouble("the cluster lets no pod of it in: names", own=True, stuck=True, final=True)
    report, h, _ = played({"treatment": 0, "control": 0}, {"treatment": no, "control": no})
    assert report.outcome is Outcome.INCONCLUSIVE and h._clock() < 60


def test_a_computer_that_slept_through_the_test_says_so():
    h, ex, mem, _ = rig("real_fix")
    sleep, world = h._sleep, h.metrics
    read, by_pod = world.read, world.read_pods

    async def night(s):
        await sleep(s)
        if 20 < h._clock() < 100:
            await sleep(3 * 3600)

    async def none_after(entity, metric):  # the cluster has taken the copies away meanwhile
        return None if h._clock() > 9000 and "-sd" in entity else await read(entity, metric)

    async def no_pods_after(entity, metric):
        return {} if h._clock() > 9000 and "-sd" in entity else await by_pod(entity, metric)

    h._sleep, world.read, world.read_pods = night, none_after, no_pods_after
    c = add(mem, contract(cid="fc_asleep", within=300, source="agent"))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.INCONCLUSIVE and ex.arms == {}
    assert "nobody looked for 3 hours during the test, because this computer slept or was cut off: " in report.detail


# ── when the copies may go ──────────────────────────────────────────

def leaving(back_after):
    """A test at whose end an autoscaler had taken two of four pods away. They are back so long after one copy is left."""
    h, ex, mem, events = rig("real_fix")
    begin, said, thin = ex.create_arms, [], []

    async def create_arms(*a, **kw):
        return {**await begin(*a, **kw), "stood": 4}

    async def short_of(arms):
        said.append(h._clock())
        return 2 if not thin or h._clock() - thin[0] < back_after else 0

    async def thin_out(arms):
        thin.append(h._clock())

    ex.create_arms, ex.short_of, ex.thin_out = create_arms, short_of, thin_out
    c = add(mem, contract(cid="fc_leave1", within=300, source="agent"))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED and ex.arms == {} and len(thin) == 1
    return said[-1] - thin[0], [e for e in events if e["type"] == "canary_leaving"]


def test_a_copy_stays_until_the_workload_has_its_pods_back():
    stayed, told = leaving(back_after=30)
    assert 30 <= stayed <= 40
    assert "has 2 ready pods fewer than when the test began: one unchanged copy stays until they are back, 2 minutes at most" in told[0]["content"]


def test_but_not_for_ever():
    assert leaving(back_after=10**6)[0] <= 125


def test_on_the_cluster_one_unchanged_copy_is_left(cluster):
    ex, made = arms(cluster, really=True)
    assert run(ex.short_of(made)) == 0
    cluster.objects[("deployment", "shop", "checkout")]["status"]["availableReplicas"] = 1
    assert run(ex.short_of(made)) == 1
    run(ex.thin_out(made))
    left = copies_made(cluster)
    assert [(o["metadata"]["labels"][ARM_LABEL], o["spec"]["replicas"]) for o in left] == [("baseline", 1)]
    run(ex.delete_arms(made))
    assert copies_made(cluster) == []


# ── the copies of `sniffdog tune` ───────────────────────────────────

def tuner(cluster, *memory, stood=2):
    from backend.harness import tune as T

    dep = cluster.objects[("deployment", "shop", "checkout")]
    dep["status"]["availableReplicas"] = stood
    plan, problems = T.plan_tune(dep, [cluster.objects[("service", "shop", "checkout")]], T.parse_settings(None, ",".join(memory), None),
                                 "smallest", "down", None, None)
    assert problems == []
    clock = FakeClock()
    return T.Tuner(plan, cluster.apps, cluster.core, lambda *a: 1.0, T.Config(seconds=120), clock=clock.now,
                   sleep=lambda s: setattr(clock, "t", clock.t + s)), dep, clock


def test_tune_hears_which_of_its_sizes_is_not_allowed(cluster):
    def admit(kind, o):
        if kind == "pod" and o["spec"]["containers"][0]["resources"]["limits"]["memory"] == "128Mi":
            raise says(403, 'pods "x" is forbidden: minimum memory usage per Container is 200Mi, but request is 128Mi')

    cluster.admit = admit
    t, dep, _ = tuner(cluster, "128Mi", "256Mi")
    assert t.dry_run(dep) == ["memory 128Mi: minimum memory usage per Container is 200Mi, but request is 128Mi"]
    cluster.admit = None
    assert t.dry_run(dep) == []
    cluster.add("resourcequota", quota({"pods": "5"}, {"pods": "2"}))
    assert t.dry_run(dep) == ["there is no room for 3 copies: the quota compute has 3 of 5 pods left, they take 3, and 1 stays free for a pod of "
                              "its own"]


def test_tune_makes_copies_that_push_nobody_out_and_wear_an_owner_where_that_is_asked_for(cluster):
    def admit(kind, o):
        if kind == "deployment" and "owner" not in o["metadata"]["labels"]:
            raise says(403, 'admission webhook "o.example.com" denied the request: every Deployment needs an owner label')

    cluster.admit = admit
    t, dep, _ = tuner(cluster, "128Mi", "256Mi")
    dep["spec"]["template"]["spec"]["priorityClassName"] = "business-critical"
    t.create(dep)
    made = copies_made(cluster)
    assert len(made) == 3 and all(o["metadata"]["labels"]["owner"] == "payments" for o in made)
    cluster.admit = None
    t.cleanup()
    t, dep, _ = tuner(cluster, "128Mi", "256Mi")
    t.create(dep)
    assert all("priorityClassName" not in o["spec"]["template"]["spec"] for o in copies_made(cluster))


def test_tune_leaves_when_the_workload_has_its_pods_back(cluster):
    t, dep, clock = tuner(cluster, "128Mi", "256Mi", stood=4)
    t.create(dep)
    t.hand_back()
    assert clock.t == 0 and len(copies_made(cluster)) == 3  # nothing is missing: cleanup takes them all at once
    dep["status"]["availableReplicas"] = 2
    t.hand_back()
    assert 115 <= clock.t <= 130 and len(copies_made(cluster)) == 1 and "fewer pods than before" in t.phase
    t.cleanup()
    assert copies_made(cluster) == []


# ── test copies are not incidents ───────────────────────────────────

def test_a_copy_is_known_by_its_labels_and_by_its_name():
    from backend.harness import workload as C

    assert C.is_copy({"metadata": {"labels": {ARM_LABEL: "treatment"}}}) and C.is_copy({"metadata": {"labels": {"sniffdog.io/tune-arm": "a"}}})
    assert not C.is_copy({"metadata": {"labels": {"app": "checkout"}}})
    assert C.is_copy({"metadata": {"name": "x.1"}, "involvedObject": {"kind": "Pod", "name": "checkout-sdt1a2b3c-7d9f8c6b5-x2x9q"}})
    for name in ("checkout-sdt1a2b3c", "checkout-sdb1a2b3c-7d9f8c6b5-x2x9q", "checkout-tuab3k1-7d9f8c6b5-x2x9q"):
        assert C.copy_name(name), name
    for name in ("checkout-7d9f8c6b5-x2x9q", "sdt-reader-7d9f8c6b5-x2x9q", "status-tuesday", "checkout"):
        assert not C.copy_name(name), name


def crashed(name, labels):
    ended = "2026-12-23T18:00:00Z"
    return {"metadata": {"name": f"{name}-7d9f8c6b5-x2x9q", "namespace": "shop", "labels": labels, "creationTimestamp": ended,
                         "ownerReferences": [{"kind": "ReplicaSet", "name": f"{name}-7d9f8c6b5"}]},
            "spec": {"containers": [{"name": "app", "image": "shop/checkout:3"}]},
            "status": {"phase": "Running", "startTime": ended, "containerStatuses": [
                {"name": "app", "restartCount": 5, "ready": False, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                 "lastState": {"terminated": {"exitCode": 1, "reason": "Error", "finishedAt": ended}}}]}}


def test_a_copy_that_crashes_is_in_no_brief_and_no_check():
    from backend.harness import casualties
    from backend.harness.checks.base import Snapshot, run as checks

    now = casualties.ts("2026-12-23T18:05:00Z")
    pods = [crashed("checkout", {"app": "checkout"}), crashed("checkout-sdt1a2b3c", {"app": "checkout", ARM_LABEL: "treatment"})]
    serious, minor = casualties.build(casualties.Evidence(pods=pods, prom_restarts={
        ("shop", "checkout-sdt9f8e7d-7d9f8c6b5-aaaaa", "app"): 4}), now - 3600, now)
    assert [c.workload for c in serious + minor] == ["checkout"]
    snap = Snapshot(objects={"pods": pods, "events": [{"involvedObject": {"name": "checkout-sdt1a2b3c-7d9f8c6b5-x2x9q"}, "reason": "BackOff"}]},
                    now=now)
    checks(snap)
    assert [p["metadata"]["name"] for p in snap.get("pods")] == ["checkout-7d9f8c6b5-x2x9q"] and snap.get("events") == []


# ── what the person who approves is told ────────────────────────────

def test_the_question_says_how_many_copies_run_and_what_another_version_shares():
    from sniffdog.ask_person import question

    memory = fix().model_dump(mode="json")
    image = fix(patch=ContainerPatch(container="app", image="shop/checkout:3.0")).model_dump(mode="json")
    plan = {"copies": 3, "running": 10, "share": 0.188, "spread": {}}
    asked = question({"agent": "claude", "copies": plan}, memory)
    assert ("It is tested on 3 copies next to 3 unchanged ones, all taking live traffic; the changed ones get about 19% of it while the test "
            "runs. The copies serve real requests until the test ends, then they are removed. The deployment itself is not changed."
            ) in asked and "another version" not in asked
    assert "The copies with the change run another version against the same databases and queues as production" in question(
        {"agent": "claude", "copies": plan}, image)
    narrow = question({"agent": "claude", "copies": {**plan, "copies": 1, "narrow": "the quota compute has 1Gi of 4Gi limits.memory left"}}, memory)
    assert "More copies don't fit (the quota compute has 1Gi of 4Gi limits.memory left), so a small effect may stay undecided" in narrow


# ── what the agent hears when it submits ────────────────────────────

def submitted(cluster, **change):
    h, _, mem, _ = rig("real_fix")
    h.executor = executor(cluster)
    ws = Workspace(mem)
    agent, _ = ws.create_agent("bits")
    ref = Referee(h, workspace=ws)
    done = run(ref.submit(Submission(
        workload={"namespace": "shop", "deployment": "checkout"}, change=[ContainerPatch(container="app", **change)],
        claim={"metric": "memory_usage", "direction": "down", "min_effect_pct": 10}), agent))
    return done, ref.view(done["submission_id"])


def test_a_change_the_cluster_would_never_allow_is_told_at_once(cluster):
    def admit(kind, o):
        if kind == "pod" and o["spec"]["containers"][0]["resources"]["limits"]["memory"] == "1Gi":
            raise says(403, f'pods "x" is forbidden: {LIMIT}')

    cluster.admit = admit
    done, view = submitted(cluster, resources={"limits": {"memory": "1Gi"}})
    assert done["status"] == "blocked" and view["sentence"] == f"Blocked: shop/checkout can't have this change: {LIMIT}. Nothing was changed."
    assert submitted(cluster, resources={"limits": {"memory": "384Mi"}})[0]["status"] == "awaiting_approval"


def test_where_there_is_no_room_for_copies_its_own_pods_are_offered_or_it_is_said(cluster):
    cluster.add("resourcequota", quota({"pods": "3"}, {"pods": "2"}))
    done, view = submitted(cluster, resources={"limits": {"memory": "384Mi"}})
    assert done["verification"] != "causal"  # what copies would need is said, so that whoever can make room for them does
    assert ("there is no room for copies: the quota compute has 1 of 3 pods left, a copy with the change and one without take 2, and 1 stays "
            "free for a pod of its own") in view["sentence"]


def test_a_workload_that_could_not_get_a_pod_back_loses_none_for_a_test(cluster):
    cluster.admit = lambda kind, o: (_ for _ in ()).throw(says(403, f'pods "x" is forbidden: {SECURITY}')) if kind == "pod" else None
    done, view = submitted(cluster, resources={"limits": {"memory": "384Mi"}})
    assert done["status"] == "blocked" and view["sentence"].startswith("Blocked: a pod of shop/checkout that stops now does not come back")


def test_an_account_that_may_only_read_can_still_submit(cluster):
    def admit(kind, o):
        raise says(403, f'{kind}s is forbidden: User "agent" cannot create resource "{kind}s" in API group "" in the namespace "shop"')

    cluster.admit = admit
    assert submitted(cluster, resources={"limits": {"memory": "384Mi"}})[0]["status"] == "awaiting_approval"


def test_a_fix_for_what_is_there_already_is_told_so(cluster):
    now = cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]
    with pytest.raises(Refused, match="shop/checkout has this already, so nothing would change"):
        submitted(cluster, image=now["image"])
    assert submitted(cluster, image="shop/checkout:other")[0]["status"] == "awaiting_approval"
