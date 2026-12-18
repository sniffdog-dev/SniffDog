"""Storage checks: claims that cannot bind, volumes that cannot attach or mount, CSI drivers, space, missing config."""

import re
from datetime import datetime, timezone

from backend.harness.checks import storage as s
from backend.harness.checks.base import SEVERITIES, Snapshot, ts

NOW = ts("2026-12-18T12:00:00Z")


def at(ago):
    return datetime.fromtimestamp(NOW - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(metrics=None, **objects):
    return Snapshot(objects=objects, metrics=metrics or {}, now=NOW)


def found(fn, sn):
    out = list(fn(sn))
    for f in out:  # every finding is well formed, whoever the test is about
        assert f.check == fn.__name__ and f.area == "storage" and f.severity in SEVERITIES
        assert f.title and len(f.title) <= 230 and f.cause and f.next_step and len(f.evidence) <= 5
        assert "get secret" not in f.command
        # only `ref` keeps the kind in its path: a title says "Deployment shop/web"
        assert not re.search(
            r"\w/(deployment|statefulset|daemonset|poddisruptionbudget|persistentvolumeclaim|cronjob|job|horizontalpodautoscaler|pod|configmap|secret)/",
            f.title,
        ), f.title
    return out


def sc(name="gp3", provisioner="ebs.csi.aws.com", default=False, mode="Immediate", expand=True):
    return {
        "metadata": {
            "name": name,
            "annotations": {"storageclass.kubernetes.io/is-default-class": "true"} if default else {},
        },
        "provisioner": provisioner,
        "volumeBindingMode": mode,
        "allowVolumeExpansion": expand,
    }


def pvc(
    name="data",
    ns="shop",
    phase="Pending",
    cls=None,
    age=1800,
    volume=None,
    request="10Gi",
    capacity=None,
    conditions=None,
    allocated=None,
):
    spec = {"resources": {"requests": {"storage": request}}}
    if cls is not None:
        spec["storageClassName"] = cls
    if volume:
        spec["volumeName"] = volume
    st = {"phase": phase}
    if capacity:
        st["capacity"] = {"storage": capacity}
    if conditions:
        st["conditions"] = conditions
    if allocated:
        st["allocatedResourceStatuses"] = {"storage": allocated}
    return {"metadata": {"name": name, "namespace": ns, "creationTimestamp": at(age)}, "spec": spec, "status": st}


def pod(
    name="app-0",
    ns="shop",
    claim=None,
    node="n1",
    ready=False,
    phase="Pending",
    age=1800,
    waiting="ContainerCreating",
    waiting_message="",
    args=None,
    volumes=None,
    owner=None,
):
    vols = list(volumes or [])
    if claim:
        vols.append({"name": "data", "persistentVolumeClaim": {"claimName": claim}})
    meta = {"name": name, "namespace": ns, "creationTimestamp": at(age)}
    if owner:
        meta["ownerReferences"] = [{"kind": owner, "name": "x", "controller": True}]
    return {
        "metadata": meta,
        "spec": {"nodeName": node, "volumes": vols, "containers": [{"name": "c", "image": "i", "args": args or []}]},
        "status": {
            "phase": phase,
            "conditions": [
                {"type": "Ready", "status": "True" if ready else "False", "lastTransitionTime": at(age - 5)}
            ],
            "containerStatuses": [
                {
                    "name": "c",
                    "ready": ready,
                    "restartCount": 0,
                    "state": {"waiting": {"reason": waiting, "message": waiting_message}}
                    if waiting
                    else {"running": {}},
                }
            ],
        },
    }


def event(kind, name, reason, message, ns="shop", ago=120, type_="Warning"):
    return {
        "involvedObject": {"kind": kind, "name": name, "namespace": ns},
        "reason": reason,
        "message": message,
        "type": type_,
        "lastTimestamp": at(ago),
    }


def pv(name, phase="Bound", claim=None, cls="", message=None):
    st = {"phase": phase, **({"message": message} if message else {})}
    spec = {"storageClassName": cls, "persistentVolumeReclaimPolicy": "Retain", "capacity": {"storage": "10Gi"}}
    if claim:
        spec["claimRef"] = {"namespace": claim[0], "name": claim[1], "uid": "old"}
    return {"metadata": {"name": name}, "spec": spec, "status": st}


def node(name, ready=True, since=1200):
    return {
        "metadata": {"name": name},
        "spec": {},
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "Unknown", "lastTransitionTime": at(since)}]
        },
    }


def va(name, volume, node_name, attached=True, attach_error=None, detach_error=None, deleting=None, age=3600):
    st = {"attached": attached}
    if attach_error:
        st["attachError"] = {"message": attach_error, "time": at(60)}
    if detach_error:
        st["detachError"] = {"message": detach_error, "time": at(60)}
    meta = {"name": name, "creationTimestamp": at(age)}
    if deleting:
        meta["deletionTimestamp"] = at(deleting)
    return {
        "metadata": meta,
        "spec": {"attacher": "ebs.csi.aws.com", "nodeName": node_name, "source": {"persistentVolumeName": volume}},
        "status": st,
    }


def vec(**series):
    """A Prometheus vector: name=(namespace, pvc, value)."""
    return [
        {"metric": {"namespace": ns, "persistentvolumeclaim": c}, "value": [0, str(v)]} for ns, c, v in series.values()
    ]


# ── Pending claims ───────────────────────────────────────────────────────────


def test_a_claim_naming_a_storageclass_that_does_not_exist():
    sn = snap(
        persistentvolumeclaims=[pvc(cls="fast-ssd")],
        storageclasses=[sc(default=True)],
        pods=[pod(claim="data")],
        events=[],
    )
    (f,) = found(s.pvc_pending, sn)
    assert (f.severity, f.ref) == ("broken", "shop/persistentvolumeclaim/data")
    assert "fast-ssd" in f.title and "does not exist" in f.title and "gp3" in f.next_step


def test_a_claim_with_no_class_and_no_default_class():
    sn = snap(persistentvolumeclaims=[pvc()], storageclasses=[sc()], persistentvolumes=[], pods=[], events=[])
    (f,) = found(s.pvc_pending, sn)
    assert f.severity == "notice" and "default StorageClass" in f.title and "is-default-class" in f.next_step


def test_a_provisioner_that_fails_and_a_quota_are_told_apart():
    fail = event(
        "PersistentVolumeClaim",
        "data",
        "ProvisioningFailed",
        (
            'failed to provision volume with StorageClass "gp3": rpc error: code = Internal desc = Could not create '
            'volume "pvc-1": UnauthorizedOperation'
        ),
    )
    quota = event(
        "PersistentVolumeClaim",
        "logs",
        "ProvisioningFailed",
        "failed to provision volume: rpc error: code = ResourceExhausted desc = quota exceeded for disks in region",
    )
    sn = snap(
        persistentvolumeclaims=[pvc(cls="gp3"), pvc("logs", cls="gp3")],
        storageclasses=[sc()],
        pods=[pod(claim="data"), pod("l", claim="logs")],
        events=[fail, quota],
    )
    out = {f.ref.split("/")[-1]: f for f in found(s.pvc_pending, sn)}
    assert "UnauthorizedOperation" in " ".join(out["data"].evidence) and "failing" in out["data"].title
    assert "quota" in out["logs"].title and out["logs"].severity == "broken"


def test_waiting_for_the_first_consumer_is_normal_and_so_is_a_new_or_bound_claim():
    wffc = sc("local", provisioner="rancher.io/local-path", default=True, mode="WaitForFirstConsumer")
    sn = snap(
        persistentvolumeclaims=[
            pvc(cls="local"),
            pvc("new", cls="local", age=60),
            pvc("bound", phase="Bound", cls="local", volume="pv1"),
        ],
        storageclasses=[wffc],
        pods=[],
        events=[
            event(
                "PersistentVolumeClaim",
                "data",
                "WaitForFirstConsumer",
                "waiting for first consumer to be created before binding",
                type_="Normal",
            )
        ],
    )
    assert found(s.pvc_pending, sn) == []


def test_a_static_claim_needs_a_matching_available_volume():
    sn = snap(
        persistentvolumeclaims=[pvc(cls="")],
        storageclasses=[sc()],
        persistentvolumes=[],
        pods=[pod(claim="data")],
        events=[],
    )
    (f,) = found(s.pvc_pending, sn)
    assert "no available PersistentVolume" in f.title
    sn = snap(
        persistentvolumeclaims=[pvc(cls="")],
        storageclasses=[sc()],
        pods=[pod(claim="data")],
        events=[],
        persistentvolumes=[pv("pv-a", phase="Available", cls="")],
    )
    assert found(s.pvc_pending, sn) == []


def test_a_claim_waiting_for_a_provisioner_that_is_not_running_is_left_to_the_driver_finding():
    wait = event(
        "PersistentVolumeClaim",
        "data",
        "ExternalProvisioning",
        (
            'waiting for a volume to be created, either by external provisioner "ebs.csi.aws.com" or manually created '
            "by "
            "system administrator"
        ),
        type_="Normal",
    )
    sn = snap(
        persistentvolumeclaims=[pvc(cls="gp3")],
        storageclasses=[sc()],
        pods=[pod(claim="data")],
        events=[wait],
        csidrivers=[],
    )
    assert found(s.pvc_pending, sn) == []
    (f,) = found(s.csi_driver_unavailable, sn)
    assert f.severity == "broken" and "ebs.csi.aws.com" in f.title and "no pod" in f.cause


def test_a_provisioner_that_is_running_but_silent():
    wait = event(
        "PersistentVolumeClaim",
        "data",
        "ExternalProvisioning",
        (
            'waiting for a volume to be created, either by external provisioner "ebs.csi.aws.com" or manually created '
            "by "
            "system administrator"
        ),
        type_="Normal",
        ago=900,
    )
    ctrl = pod(
        "ebs-csi-controller-0",
        "kube-system",
        ready=True,
        phase="Running",
        waiting=None,
        owner="ReplicaSet",
        args=["--driver=ebs.csi.aws.com"],
    )
    sn = snap(
        persistentvolumeclaims=[pvc(cls="gp3")],
        storageclasses=[sc()],
        pods=[pod(claim="data"), ctrl],
        events=[wait],
        csidrivers=[{"metadata": {"name": "ebs.csi.aws.com"}}],
    )
    (f,) = found(s.pvc_pending, sn)
    assert "has not created the volume" in f.title and found(s.csi_driver_unavailable, sn) == []


def test_pending_claims_with_missing_fields_do_not_crash():
    sn = snap(
        persistentvolumeclaims=[{"metadata": {"name": "x"}}, {"status": None}, pvc()],
        storageclasses=[{}],
        pods=[],
        events=[],
    )
    assert [f.severity for f in found(s.pvc_pending, sn)] in ([], ["notice"])


# ── lost claims and volumes still needed ─────────────────────────────────────


def test_a_lost_claim_is_broken_when_a_pod_uses_it():
    sn = snap(persistentvolumeclaims=[pvc(phase="Lost", cls="gp3", volume="pvc-1")], pods=[pod(claim="data")])
    (f,) = found(s.pvc_lost, sn)
    assert f.severity == "broken" and "pvc-1" in f.title and "Lost" in f.title


def test_a_released_volume_that_a_new_claim_needs():
    sn = snap(
        persistentvolumes=[
            pv("pvc-old", phase="Released", claim=("shop", "data")),
            pv("pvc-spare", phase="Released", claim=("shop", "gone")),
            pv("pvc-ok", phase="Bound", claim=("shop", "x")),
        ],
        persistentvolumeclaims=[pvc(cls="")],
        storageclasses=[sc()],
        pods=[pod(claim="data")],
        statefulsets=[],
    )
    (f,) = found(s.pv_released_still_needed, sn)
    assert f.ref == "persistentvolume/pvc-old" and f.severity == "broken"
    assert "claimRef" in f.next_step and "shop/data" in f.title


def test_a_failed_volume_and_a_statefulset_waiting_for_it():
    sts = {
        "metadata": {"name": "db", "namespace": "shop"},
        "spec": {"replicas": 2, "volumeClaimTemplates": [{"metadata": {"name": "data"}}]},
    }
    sn = snap(
        persistentvolumes=[pv("pvc-9", phase="Failed", claim=("shop", "data-db-1"), message="error deleting volume")],
        persistentvolumeclaims=[],
        statefulsets=[sts],
        pods=[pod("db-1", claim="data-db-1", owner="StatefulSet")],
    )
    (f,) = found(s.pv_released_still_needed, sn)
    assert "error deleting volume" in f.cause and "Failed" in f.title


# ── mount and attach failures ────────────────────────────────────────────────

MULTI = (
    'Multi-Attach error for volume "pvc-1111" Volume is already exclusively attached to one node and can\'t be '
    "attached to another"
)


def test_multi_attach_names_the_node_still_holding_the_volume():
    claim = pvc("data-db-0", phase="Bound", cls="gp3", volume="pvc-1111", capacity="10Gi")
    sn = snap(
        pods=[pod("db-0", claim="data-db-0", node="n1")],
        events=[event("Pod", "db-0", "FailedAttachVolume", MULTI)],
        persistentvolumeclaims=[claim],
        volumeattachments=[va("csi-1", "pvc-1111", "ip-10-0-2-9")],
        nodes=[node("n1"), node("ip-10-0-2-9", ready=False)],
    )
    (f,) = found(s.volume_mount_failures, sn)
    assert f.severity == "broken" and "ip-10-0-2-9" in f.title and "db-0" in f.title
    assert "not Ready" in f.cause and "powered off" in f.next_step


def test_multi_attach_with_the_holding_pod_still_running_elsewhere():
    msg = 'Multi-Attach error for volume "pvc-1111" Volume is already used by pod(s) db-old'
    claim = pvc("data-db-0", phase="Bound", cls="gp3", volume="pvc-1111", capacity="10Gi")
    sn = snap(
        pods=[
            pod("db-0", claim="data-db-0", node="n1"),
            pod("db-old", claim="data-db-0", node="n2", ready=True, phase="Running", waiting=None),
        ],
        events=[event("Pod", "db-0", "FailedAttachVolume", msg)],
        persistentvolumeclaims=[claim],
        volumeattachments=[],
        nodes=[node("n1"), node("n2")],
    )
    (f,) = found(s.volume_mount_failures, sn)
    assert "n2" in f.title and "db-old" in " ".join(f.evidence)


def test_other_attach_and_mount_failures_are_grouped_by_cause():
    limit = (
        'AttachVolume.Attach failed for volume "pvc-2" : rpc error: code = ResourceExhausted desc = Attach volume '
        "limit exceeded for node"
    )
    nfs = (
        'MountVolume.SetUp failed for volume "share" : mount failed: exit status 32 mount.nfs: access denied by '
        "server while mounting 10.0.0.9:/export"
    )
    sn = snap(
        pods=[pod("a", claim="x"), pod("b"), pod("c")],
        persistentvolumeclaims=[],
        events=[
            event("Pod", "a", "FailedAttachVolume", limit),
            event("Pod", "b", "FailedMount", nfs),
            event("Pod", "c", "FailedMount", nfs),
        ],
    )
    out = found(s.volume_mount_failures, sn)
    assert len(out) == 2 and {f.severity for f in out} == {"broken"}
    assert any("2 pods" in f.title and "access denied" in " ".join(f.evidence) for f in out)
    assert any("limit" in f.cause for f in out)


def test_old_events_on_pods_that_are_running_now_or_missing_config_or_csi_are_not_mount_failures():
    old = event("Pod", "a", "FailedMount", "MountVolume.SetUp failed: timed out", ago=3000)
    gone = event("Pod", "ghost", "FailedMount", "MountVolume.SetUp failed: timed out")
    cfg = event(
        "Pod", "c", "FailedMount", 'MountVolume.SetUp failed for volume "cfg" : configmap "app-config" not found'
    )
    csi = event(
        "Pod", "d", "FailedMount", "driver name ebs.csi.aws.com not found in the list of registered CSI drivers"
    )
    sn = snap(
        pods=[pod("a", ready=True, phase="Running", waiting=None), pod("c"), pod("d"), pod("e", age=60)],
        events=[old, gone, cfg, csi, event("Pod", "e", "FailedMount", "timed out")],
        persistentvolumeclaims=[],
    )
    assert found(s.volume_mount_failures, sn) == []


def test_volume_attachment_errors():
    sn = snap(
        volumeattachments=[
            va(
                "csi-a",
                "pvc-1",
                "n1",
                attached=False,
                attach_error="rpc error: code = Internal desc = InvalidVolume.NotFound: pvc-1",
            ),
            va("csi-b", "pvc-2", "n2", detach_error="timed out detaching"),
            va("csi-c", "pvc-3", "n3", deleting=1500),
            va("csi-d", "pvc-4", "n4"),
        ]
    )
    out = {f.severity: f for f in found(s.volume_attachment_errors, sn)}
    assert out["broken"].ref == "volumeattachment/csi-a" and "NotFound" in " ".join(out["broken"].evidence)
    assert "detach" in out["at_risk"].title
    assert (
        found(s.volume_attachment_errors, snap(volumeattachments=[va("x", "pvc-4", "n4"), {"metadata": {"name": "y"}}]))
        == []
    )


# ── CSI drivers ──────────────────────────────────────────────────────────────


def test_a_csi_node_plugin_that_is_not_registered_on_some_nodes():
    node_pod = pod(
        "ebs-csi-node-x",
        "kube-system",
        node="n2",
        ready=False,
        phase="Running",
        waiting=None,
        owner="DaemonSet",
        age=3000,
        volumes=[{"name": "p", "hostPath": {"path": "/var/lib/kubelet/plugins/ebs.csi.aws.com/"}}],
    )
    node_pod["status"]["containerStatuses"][0] = {
        "name": "c",
        "ready": False,
        "restartCount": 9,
        "state": {"waiting": {"reason": "CrashLoopBackOff"}},
    }
    msg = (
        'MountVolume.MountDevice failed for volume "pvc-1" : driver name ebs.csi.aws.com not found in the list of '
        "registered CSI drivers"
    )
    sn = snap(
        persistentvolumeclaims=[pvc(phase="Bound", cls="gp3", volume="pvc-1")],
        storageclasses=[sc()],
        csidrivers=[{"metadata": {"name": "ebs.csi.aws.com"}}],
        nodes=[node("n1"), node("n2")],
        pods=[node_pod, pod("db-0", claim="data", node="n2")],
        events=[event("Pod", "db-0", "FailedMount", msg)],
    )
    (f,) = found(s.csi_driver_unavailable, sn)
    assert f.severity == "broken" and "n2" in f.title and "not registered" in f.cause
    assert "ebs-csi-node-x" in " ".join(f.evidence)


def test_a_csi_controller_that_is_down_and_a_healthy_driver():
    ctrl = pod(
        "ebs-csi-controller-1",
        "kube-system",
        ready=False,
        phase="Running",
        waiting=None,
        age=3000,
        owner="ReplicaSet",
        args=["--driver=ebs.csi.aws.com"],
    )
    ctrl["status"]["containerStatuses"][0] = {
        "name": "c",
        "ready": False,
        "restartCount": 5,
        "state": {"waiting": {"reason": "CrashLoopBackOff"}},
    }
    base = dict(
        persistentvolumeclaims=[pvc(phase="Bound", cls="gp3", volume="pv")],
        storageclasses=[sc()],
        csidrivers=[{"metadata": {"name": "ebs.csi.aws.com"}}],
        events=[],
        nodes=[node("n1")],
    )
    (f,) = found(s.csi_driver_unavailable, snap(pods=[ctrl], **base))
    assert f.severity == "broken" and "controller" in f.title
    ok = pod(
        "ebs-csi-controller-1",
        "kube-system",
        ready=True,
        phase="Running",
        waiting=None,
        args=["--driver=ebs.csi.aws.com"],
    )
    assert found(s.csi_driver_unavailable, snap(pods=[ok], **base)) == []
    # a managed control plane runs the controller where we cannot see it: nothing to say while the CSIDriver exists
    assert found(s.csi_driver_unavailable, snap(pods=[], **base)) == []


def test_an_unused_class_or_a_builtin_provisioner_is_not_a_missing_driver():
    sn = snap(
        persistentvolumeclaims=[pvc(phase="Bound", cls="local", volume="pv")],
        storageclasses=[sc(), sc("local", "kubernetes.io/no-provisioner")],
        csidrivers=[],
        pods=[],
        events=[],
        nodes=[],
    )
    assert found(s.csi_driver_unavailable, sn) == []


# ── space ────────────────────────────────────────────────────────────────────


def test_volumes_nearly_out_of_space_or_inodes():
    claim = pvc("pgdata", phase="Bound", cls="gp3", volume="pv", capacity="100Gi")
    sn = snap(
        persistentvolumeclaims=[claim],
        storageclasses=[sc()],
        metrics={
            "volume_free": vec(a=("shop", "pgdata", 0.04), b=("shop", "logs", 0.5)),
            "volume_inodes_free": vec(a=("shop", "pgdata", 0.01)),
        },
    )
    out = found(s.volume_filling, sn)
    assert sorted((f.severity, "inodes" in f.title) for f in out) == [("at_risk", False), ("broken", True)]
    space = next(f for f in out if "inodes" not in f.title)
    assert "shop/pgdata" in space.title and "4%" in space.title and "patch" in space.next_step
    no_grow = snap(
        persistentvolumeclaims=[claim],
        storageclasses=[sc(expand=False)],
        metrics={"volume_free": vec(a=("shop", "pgdata", 0.04))},
    )
    assert "does not allow" in found(s.volume_filling, no_grow)[0].next_step


def test_volumes_with_room_or_no_metrics_say_nothing():
    assert found(s.volume_filling, snap(metrics={"volume_free": vec(a=("shop", "x", 0.4))})) == []
    assert found(s.volume_filling, snap()) == []
    assert found(s.volume_filling, snap(metrics={"volume_free": [{"metric": {}, "value": [0, "NaN"]}]})) == []


def test_a_failed_resize():
    bad = pvc(
        "pgdata",
        phase="Bound",
        cls="gp3",
        volume="pv",
        request="200Gi",
        capacity="100Gi",
        conditions=[
            {
                "type": "ControllerResizeError",
                "status": "True",
                "message": "rpc error: code = Internal desc = volume modification rate limit",
            }
        ],
    )
    stuck_fs = pvc(
        "fs",
        phase="Bound",
        cls="gp3",
        volume="pv2",
        request="20Gi",
        capacity="10Gi",
        conditions=[{"type": "FileSystemResizePending", "status": "True", "lastTransitionTime": at(7200)}],
    )
    fresh = pvc(
        "grow",
        phase="Bound",
        cls="gp3",
        volume="pv3",
        request="20Gi",
        capacity="10Gi",
        conditions=[{"type": "Resizing", "status": "True", "lastTransitionTime": at(60)}],
    )
    sn = snap(
        persistentvolumeclaims=[
            bad,
            stuck_fs,
            fresh,
            pvc("ok", phase="Bound", volume="pv4", request="10Gi", capacity="10Gi"),
        ],
        events=[],
    )
    out = {f.ref.split("/")[-1]: f for f in found(s.pvc_resize_failed, sn)}
    assert (
        set(out) == {"pgdata", "fs"}
        and out["pgdata"].severity == "at_risk"
        and "rate limit" in " ".join(out["pgdata"].evidence)
    )
    assert out["fs"].severity == "notice" and "restart" in out["fs"].next_step.lower()


# ── ConfigMaps and Secrets that are not there ────────────────────────────────


def test_pods_waiting_for_a_configmap_and_a_secret_that_do_not_exist():
    cfg = 'MountVolume.SetUp failed for volume "cfg" : configmap "app-config" not found'
    sec = pod(
        "w2", waiting="CreateContainerConfigError", waiting_message='secret "db-creds" not found', phase="Pending"
    )
    sn = snap(
        pods=[pod("w1"), pod("w3"), sec],
        events=[event("Pod", "w1", "FailedMount", cfg), event("Pod", "w3", "FailedMount", cfg)],
    )
    out = {f.title.split()[0] + " " + f.title.split()[1]: f for f in found(s.pods_waiting_for_config, sn)}
    cm, sc_ = out["ConfigMap shop/app-config"], out["Secret shop/db-creds"]
    assert cm.severity == "broken" and "2 pods" in cm.title and "kubectl -n shop get configmap app-config" == cm.command
    assert "get secret" not in sc_.command and "describe pod w2" in sc_.command


def test_a_missing_key_and_pods_that_are_new_or_fine():
    key = pod(
        "k",
        waiting="CreateContainerConfigError",
        waiting_message="couldn't find key LOG_LEVEL in ConfigMap shop/app-config",
        phase="Pending",
    )
    new = pod(
        "n", age=60, waiting="CreateContainerConfigError", waiting_message='secret "later" not found', phase="Pending"
    )
    ok = pod("fine", ready=True, phase="Running", waiting=None)
    sn = snap(pods=[key, new, ok], events=[event("Pod", "fine", "FailedMount", 'secret "x" not found', ago=3000)])
    (f,) = found(s.pods_waiting_for_config, sn)
    assert "LOG_LEVEL" in f.title and "ConfigMap" in f.title


def test_every_check_survives_null_and_missing_fields():
    junk = [
        None,
        {},
        {"metadata": None, "spec": None, "status": None},
        {"metadata": {"name": "x"}, "spec": {"volumes": None}},
    ]
    objs = {
        k: junk
        for k in (
            "pods",
            "events",
            "persistentvolumeclaims",
            "persistentvolumes",
            "storageclasses",
            "volumeattachments",
            "csidrivers",
            "nodes",
            "statefulsets",
            "resourcequotas",
        )
    }
    objs = {k: [o for o in v if o is not None] for k, v in objs.items()}
    for fn in (
        s.pvc_pending,
        s.pvc_lost,
        s.pv_released_still_needed,
        s.volume_mount_failures,
        s.volume_attachment_errors,
        s.csi_driver_unavailable,
        s.volume_filling,
        s.pvc_resize_failed,
        s.pods_waiting_for_config,
    ):
        assert isinstance(found(fn, snap(**objs)), list)


def _mine(module):
    from backend.harness.checks import base

    return [c.fn for c in base._CHECKS.values() if c.fn.__module__ == module.__name__]


def test_a_healthy_cluster_gets_no_finding_at_all():
    """A kind-style cluster: a default WaitForFirstConsumer class, a claim nobody mounts yet, bound volumes."""
    local = sc("standard", provisioner="rancher.io/local-path", default=True, mode="WaitForFirstConsumer")
    bound = pvc("data", phase="Bound", cls="standard", volume="pv-1", capacity="10Gi")
    healthy = snap(
        metrics={"volume_free": vec(a=("shop", "data", 0.6)), "volume_inodes_free": vec(a=("shop", "data", 0.9))},
        storageclasses=[local],
        persistentvolumeclaims=[pvc("unmounted", cls="standard"), bound],
        persistentvolumes=[pv("pv-1", claim=("shop", "data")), pv("pv-old", phase="Released", claim=("shop", "x"))],
        pods=[pod("app-0", claim="data", ready=True, phase="Running", waiting=None)],
        events=[event("Pod", "app-0", "Pulled", "ok", type_="Normal")],
        volumeattachments=[va("csi-1", "pv-1", "n1")],
        csidrivers=[],
        nodes=[node("n1")],
    )
    for fn in _mine(s):
        assert found(fn, healthy) == [], fn.__name__


def test_every_storage_check_survives_null_and_missing_fields():
    from backend.harness.checks import base

    junk = [
        {},
        {"metadata": None, "spec": None, "status": None},
        {
            "metadata": {"name": None, "ownerReferences": None, "annotations": None},
            "spec": {"volumes": None, "containers": None, "resources": None, "claimRef": None, "source": None},
            "status": {"conditions": None, "capacity": None, "containerStatuses": None, "attachError": None},
        },
    ]
    metrics = {k: [{}, {"metric": None, "value": None}] for k in base.METRICS}
    everything = Snapshot(objects={k: junk for k in base.RESOURCES}, metrics=metrics, now=NOW)
    for fn in _mine(s):
        assert isinstance(found(fn, everything), list) and found(fn, Snapshot(now=NOW)) == [], fn.__name__


def test_old_volume_and_config_events_on_a_pod_that_moved_on_are_not_current_problems():
    running_not_ready = pod("probe", ready=False, phase="Running", waiting=None)
    ev = [
        event("Pod", "probe", "FailedMount", 'MountVolume.SetUp failed for volume "d" : mount failed: timed out'),
        event("Pod", "probe", "FailedMount", 'MountVolume.SetUp failed for volume "c" : configmap "late" not found'),
    ]
    sn = snap(pods=[running_not_ready], events=ev, persistentvolumeclaims=[])
    assert found(s.volume_mount_failures, sn) == [] and found(s.pods_waiting_for_config, sn) == []


# ── review fixes ─────────────────────────────────────────────────────────────


def _multi_attach(since):
    claim = pvc("data-db-0", phase="Bound", cls="gp3", volume="pvc-1111", capacity="10Gi")
    return snap(
        pods=[pod("db-0", claim="data-db-0", node="n1")],
        events=[event("Pod", "db-0", "FailedAttachVolume", MULTI)],
        persistentvolumeclaims=[claim],
        volumeattachments=[va("csi-1", "pvc-1111", "n2")],
        nodes=[node("n1"), node("n2", ready=False, since=since)],
    )


def test_a_holder_that_went_down_seconds_ago_is_not_force_deleted():
    (f,) = found(s.volume_mount_failures, _multi_attach(since=30))
    assert "n2" in f.title and "force" not in f.next_step.lower() and "delete the node" not in f.next_step.lower()
    assert "recover" in f.next_step.lower()


def test_a_holder_down_for_minutes_gets_the_safe_advice_in_order():
    (f,) = found(s.volume_mount_failures, _multi_attach(since=1200))
    step = f.next_step
    assert "powered off" in step and "out-of-service=nodeshutdown:NoExecute" in step
    assert step.index("powered off") < step.index("out-of-service") and "Force-delete" not in step


def test_a_healthy_local_path_provisioner_is_not_a_missing_driver():
    sc_ = sc("standard", provisioner="rancher.io/local-path", default=True, mode="WaitForFirstConsumer")
    claim = pvc("data", cls="standard")
    wait = event(
        "PersistentVolumeClaim",
        "data",
        "ExternalProvisioning",
        "Waiting for a volume to be created either by the external provisioner 'rancher.io/local-path'",
    )
    sn = snap(
        persistentvolumeclaims=[claim], storageclasses=[sc_], pods=[pod(claim="data")], events=[wait], csidrivers=[]
    )
    assert found(s.csi_driver_unavailable, sn) == []


def test_a_claim_the_provisioner_refused_is_not_a_missing_driver():
    refused = event("PersistentVolumeClaim", "data", "ProvisioningFailed", "Only support ReadWriteOnce access mode")
    sn = snap(
        persistentvolumeclaims=[pvc(cls="gp3")],
        storageclasses=[sc()],
        pods=[pod(claim="data")],
        events=[refused],
        csidrivers=[],
    )
    assert found(s.csi_driver_unavailable, sn) == []
    (f,) = found(s.pvc_pending, sn)
    assert "failing" in f.title


def test_a_new_claim_or_one_that_provisions_dynamically_does_not_need_the_released_volume():
    old = pv("pvc-old", phase="Released", claim=("shop", "data"))
    fresh = snap(persistentvolumes=[old], persistentvolumeclaims=[pvc(cls="", age=20)], storageclasses=[sc()], pods=[])
    assert found(s.pv_released_still_needed, fresh) == []
    dynamic = snap(
        persistentvolumes=[old],
        persistentvolumeclaims=[pvc(cls="gp3")],
        storageclasses=[sc()],
        pods=[pod(claim="data")],
    )
    assert found(s.pv_released_still_needed, dynamic) == []
    defaulted = snap(
        persistentvolumes=[old], persistentvolumeclaims=[pvc()], storageclasses=[sc(default=True)], pods=[]
    )
    assert found(s.pv_released_still_needed, defaulted) == []


def test_storage_findings_say_what_they_explain_and_whose_they_are():
    from backend.harness.checks import base

    sn = snap(
        persistentvolumeclaims=[pvc(cls="fast-ssd")],
        storageclasses=[sc(default=True)],
        pods=[pod("app-0", claim="data")],
        events=[],
    )
    (f,) = found(s.pvc_pending, sn)
    assert f.covers == {"shop/pod/app-0"} and f.namespaces == ["shop"]
    (m,) = found(s.volume_mount_failures, _multi_attach(since=1200))
    assert m.covers == {"shop/pod/db-0"} and m.namespaces == ["shop"]
    cfg = pod(
        "w2", waiting="CreateContainerConfigError", waiting_message='secret "db-creds" not found', phase="Pending"
    )
    (c,) = found(s.pods_waiting_for_config, snap(pods=[cfg], events=[]))
    assert c.covers == {"shop/pod/w2"} and c.namespaces == ["shop"]
    rank = {n: x.rank for n, x in base._CHECKS.items()}
    assert rank["pvc_pending"] == rank["pods_waiting_for_config"] == rank["csi_driver_unavailable"] == 20
    assert rank["volume_mount_failures"] == 25
    msg = "driver name ebs.csi.aws.com not found in the list of registered CSI drivers"
    node_pod = pod("db-0", claim="data", node="n2")
    csi = snap(
        persistentvolumeclaims=[pvc(phase="Bound", cls="gp3", volume="pv")],
        storageclasses=[sc()],
        csidrivers=[{"metadata": {"name": "ebs.csi.aws.com"}}],
        nodes=[node("n2")],
        pods=[node_pod],
        events=[event("Pod", "db-0", "FailedMount", msg)],
    )
    (d,) = found(s.csi_driver_unavailable, csi)
    assert d.covers == {"shop/pod/db-0"} and d.namespaces == []
