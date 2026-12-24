"""The agent sandbox: a virtual cluster with walls, a copy of one workload, and a way out through the referee.

An agent may do anything inside the sandbox. What it changed comes out as a referee submission, which a person
approves before it is tested on live traffic. This module is pure: it builds API bodies (camelCase dicts), the
diff between the sandbox and the original, and the records kept on this machine. Talking to the cluster and to
the vcluster CLI happens in ``sniffdog.sandbox_cli``.

What keeps the sandbox away from the real cluster, and who enforces it (read in vCluster 0.38 and checked on a real API server,
tests/control_plane/check_sandbox.py; vCluster makes every pod of the virtual cluster as a pod in the sandbox's own namespace, with
its labels and volumes unchanged):

* **Network**: NetworkPolicies in that namespace. They pick pods by the mark vCluster puts on everything that was made inside,
  not by a label that somebody inside could choose. Enforced by the cluster's network plugin, so a probe checks it each time.
* **Machines** (host folders, host network, privileged containers): the namespace's Pod Security level ``baseline``, enforced by
  the real API server, and once more by vCluster itself.
* **Disks**: claims are not passed on, and the namespace's quota allows none.
* **What the real cluster would take over as it is**: network storage (NFS, CSI and the like), a second network, a Service that
  claims an address of the whole cluster. No Pod Security level that lets ordinary images run covers them, so rules inside the
  virtual cluster do.
* **The control plane itself** has to reach the real API, so it stands outside of the walls. The account that an agent gets may do
  everything in the copy's namespace, and nothing with which it could send the control plane somewhere (webhooks, handmade
  endpoints) or take those rules away.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import math
import os
import re
import secrets
import shlex
import time
from pathlib import Path

SANDBOX_LABEL = "sniffdog.io/sandbox"
MADE_INSIDE = "vcluster.loft.sh/managed-by"  # vCluster sets it on every object that comes from inside, and nobody inside can change it
OLDEST_VCLUSTER = (0, 20)  # before it, vcluster.yaml looked different
EXPIRES = "sniffdog.io/expires"
MANAGED = {"app.kubernetes.io/managed-by": "sniffdog"}
PLACEHOLDER = "sniffdog-sandbox-placeholder"
MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 600, 24 * 3600, 2 * 3600

# where the probe knocks: each must FAIL for the walls to count, except the sandbox's own DNS, which must work
PROBE_IMAGE = os.getenv("SNIFFDOG_PROBE_IMAGE", "registry.k8s.io/e2e-test-images/agnhost:2.53")


def new_id() -> str:
    return "sbx-" + "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4))


def names(sid: str) -> dict:
    return {"id": sid, "vcluster": sid, "namespace": f"sniffdog-{sid}", "context": f"sniffdog-sandbox-{sid.removeprefix('sbx-')}"}


# ── the host namespace and its walls ─────────────────────────────────────────

def namespace_body(sid: str, source: str, expires: float) -> dict:
    return {"apiVersion": "v1", "kind": "Namespace",
            "metadata": {"name": names(sid)["namespace"],
                         "labels": {SANDBOX_LABEL: sid, **MANAGED, "pod-security.kubernetes.io/enforce": "baseline"},
                         "annotations": {EXPIRES: _iso(expires), "sniffdog.io/source": source,
                                         "sniffdog.io/purpose": "agent sandbox (virtual cluster); safe to delete"}}}


def settings(version: tuple[int, ...] = (), pull: list[str] | None = None) -> dict:
    """The vcluster.yaml of a sandbox: no disk and no rights outside its own namespace, no pod that reaches into a machine, and
    nothing sent to its makers. ``pull``: the Secrets of the sandbox's namespace with which its pods get their images."""
    rbac: dict = {"clusterRole": {"enabled": False}}
    if version >= (0, 32):  # rights for snapshots of disks, which a sandbox has none of; older versions don't know the setting
        rbac["enableVolumeSnapshotRules"] = {"enabled": False}
    accounts = {"advanced": {"workloadServiceAccount": {"imagePullSecrets": [{"name": n} for n in pull]}}} if pull else {}
    return {"controlPlane": {"statefulSet": {"persistence": {"volumeClaim": {"enabled": False}}}, **accounts},
            "policies": {"podSecurityStandard": "baseline"},
            "sync": {"toHost": {"persistentVolumeClaims": {"enabled": False}}},
            "rbac": rbac, "telemetry": {"enabled": False}}


def version_of(said: str) -> tuple[int, ...]:
    """``vcluster version 0.38.1`` -> (0, 38, 1); () when it says nothing of the kind."""
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", said or "")
    return tuple(int(x) for x in m.groups() if x) if m else ()


def _walled(sid: str) -> list[tuple[str, dict]]:
    """(name of the policy, which pods it holds). Two, because each alone has a gap in some version of vCluster: a pod made
    inside carries its mark, and its label ``release`` is never the one of the control plane, which has to reach the API."""
    return [("sniffdog-walls", {"matchExpressions": [{"key": "release", "operator": "NotIn", "values": [names(sid)["vcluster"]]}]}),
            ("sniffdog-walls-inside", {"matchExpressions": [{"key": MADE_INSIDE, "operator": "Exists"}]})]


def walls_bodies(sid: str, allow: list[tuple[str, int | None]] | None = None) -> list[dict]:
    """Every pod but the vCluster control plane may talk only to pods in this namespace, plus what a person
    allowed. Applied before the virtual cluster exists, so nothing ever runs without walls."""
    egress: list[dict] = [{"to": [{"podSelector": {}}]}]
    for cidr, port in allow or []:
        rule: dict = {"to": [{"ipBlock": {"cidr": cidr}}]}
        if port:
            rule["ports"] = [{"protocol": "TCP", "port": int(port)}]
        egress.append(rule)
    return [{"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
             "metadata": {"name": name, "namespace": names(sid)["namespace"], "labels": {SANDBOX_LABEL: sid, **MANAGED}},
             "spec": {"podSelector": which, "policyTypes": ["Ingress", "Egress"],
                      "ingress": [{"from": [{"podSelector": {}}]}], "egress": copy.deepcopy(egress)}} for name, which in _walled(sid)]


PODS = 25  # the most a sandbox may run, its own control plane and DNS among them


def limits_bodies(sid: str, dep: dict) -> tuple[dict, dict]:
    """(ResourceQuota, LimitRange): a sandbox takes no more of the cluster than a few pods like the copied one, no disk and no
    way in from outside. What asks for nothing counts as small."""
    from .checks.nodes import pod_requests

    pod = {"spec": ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}}
    cpu = max(4.0, math.ceil(4 * pod_requests(pod, "cpu")) + 1)
    memory = max(8, math.ceil(4 * pod_requests(pod, "memory") / 2**30) + 2)
    meta = {"namespace": names(sid)["namespace"], "labels": {SANDBOX_LABEL: sid, **MANAGED}}
    return ({"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "sniffdog-limits", **meta},
             "spec": {"hard": {"pods": str(PODS), "requests.cpu": f"{cpu:g}", "requests.memory": f"{memory}Gi",
                               "persistentvolumeclaims": "0", "services.nodeports": "0", "services.loadbalancers": "0"}}},
            {"apiVersion": "v1", "kind": "LimitRange", "metadata": {"name": "sniffdog-limits", **meta},
             "spec": {"limits": [{"type": "Container", "defaultRequest": {"cpu": "25m", "memory": "64Mi"}}]}})


def clock_body(sid: str, seconds: float) -> dict:
    """A Job that runs no pods and owns what runs in the sandbox: Kubernetes ends it at its deadline, deletes it, and what it owns
    goes with it, whether or not anybody comes back. Nobody gets a right for that, and no image is pulled."""
    from .executors import timer_body

    out = timer_body(f"{sid}-clock", names(sid)["namespace"], {SANDBOX_LABEL: sid, **MANAGED}, "", {"containers": [{"image": PROBE_IMAGE}]},
                     seconds)
    out["metadata"]["annotations"] = {"sniffdog.io/purpose": "ends the sandbox when its time is up; it runs no pods"}
    return out


# ── storage that exists outside of the sandbox ───────────────────────

# each pod has these to itself, or they come from the sandbox's own cluster
_OWN_VOLUMES = frozenset({"configMap", "downwardAPI", "emptyDir", "image", "projected", "secret"})
# every other kind a pod can name directly. They are written out, because a rule about a field that a version does not know fails
_SHARED = ("awsElasticBlockStore", "azureDisk", "azureFile", "cephfs", "cinder", "csi", "fc", "flexVolume", "flocker", "gcePersistentDisk",
           "glusterfs", "hostPath", "iscsi", "nfs", "photonPersistentDisk", "portworxVolume", "quobyte", "rbd", "scaleIO", "storageos",
           "vsphereVolume")
_SECOND_NETWORK = "k8s.v1.cni.cncf.io/networks"  # Multus: a network next to the one the walls are on


def rules() -> list[tuple[dict, dict]]:
    """(policy, binding) pairs for the virtual cluster: what vCluster would hand to the real one as it is, and may not."""
    none = " && ".join(f"!has(v.{kind})" for kind in _SHARED)
    api, out = {"apiVersion": "admissionregistration.k8s.io/v1"}, []
    for name, resource, checks in (
            ("sniffdog-pods-stay-inside", "pods", [
                (f"!has(object.spec.volumes) || object.spec.volumes.all(v, {none})", "a sandbox has no storage from outside: use an emptyDir"),
                (f"!has(object.metadata.annotations) || !('{_SECOND_NETWORK}' in object.metadata.annotations)",
                 "a sandbox has no second network")]),
            ("sniffdog-services-stay-inside", "services", [
                ("!has(object.spec.externalIPs) || object.spec.externalIPs.size() == 0",
                 "a Service in a sandbox can't claim an address of the real cluster")])):
        out.append(({**api, "kind": "ValidatingAdmissionPolicy", "metadata": {"name": name, "labels": dict(MANAGED)}, "spec": {
            "failurePolicy": "Fail", "matchConstraints": {"resourceRules": [{
                "apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE", "UPDATE"], "resources": [resource]}]},
            "validations": [{"expression": e, "message": m} for e, m in checks]}},
            {**api, "kind": "ValidatingAdmissionPolicyBinding", "metadata": {"name": name, "labels": dict(MANAGED)},
             "spec": {"policyName": name, "validationActions": ["Deny"]}}))
    return out


ACCOUNT = "sniffdog-sandbox"


def account_bodies(namespace: str) -> tuple[dict, dict, list[tuple[str, dict]]]:
    """(account, what it may read everywhere, [(namespace, what it may do there)]) in the virtual cluster, for whoever experiments."""
    def binding(kind: str, role: str) -> dict:
        return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": kind, "metadata": {"name": ACCOUNT, "labels": dict(MANAGED)},
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
                "subjects": [{"kind": "ServiceAccount", "name": ACCOUNT, "namespace": "kube-system"}]}

    return ({"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": ACCOUNT, "labels": dict(MANAGED)}},
            binding("ClusterRoleBinding", "view"),
            [(ns, binding("RoleBinding", "admin")) for ns in dict.fromkeys((namespace, "default"))])


def tries(sid: str) -> tuple[dict, dict]:
    """(a pod that names a folder of its machine, a pod that names a file server): what must be turned down, asked without
    making them (``dryRun``)."""
    def pod(volume: dict) -> dict:
        return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "sniffdog-may-this-run"}, "spec": {
            "containers": [{"name": "c", "image": PROBE_IMAGE, "volumeMounts": [{"name": "v", "mountPath": "/v"}]}],
            "volumes": [{"name": "v", **volume}]}}

    return pod({"hostPath": {"path": "/"}}), pod({"nfs": {"server": "192.0.2.1", "path": "/"}})


def parse_allow(items: list[str]) -> list[tuple[str, int | None]]:
    """`10.0.3.4/32:5432`, `10.0.0.0/16` → [(cidr, port)]. Raises ValueError with a sentence."""
    out = []
    for item in items or []:
        m = re.fullmatch(r"(\d{1,3}(?:\.\d{1,3}){3})(/\d{1,2})?(?::(\d{1,5}))?", item.strip())
        if not m:
            raise ValueError(f"'{item}' is not CIDR[:PORT], e.g. 10.0.3.4/32:5432")
        cidr = m.group(1) + (m.group(2) or "/32")
        out.append((cidr, int(m.group(3)) if m.group(3) else None))
    return out


def probe_pod(targets: list[tuple[str, str]], dns: str) -> dict:
    """A pod that knocks on each (label, host:port) and reports which answered, as one JSON line in its log.
    Positive control: the sandbox's own DNS must answer, or the probe itself is broken."""
    checks = [("dns", dns, True)] + [(label, addr, False) for label, addr in targets]
    script = " ; ".join(
        f"if /agnhost connect {addr} --timeout=4s >/dev/null 2>&1; then echo {shlex.quote(label + '=open')}; "
        f"else echo {shlex.quote(label + '=closed')}; fi"
        for label, addr, _ in checks)
    # it wears the control plane's own label: where that lets a pod through, the walls are none
    return {"apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": "sniffdog-walls-probe", "namespace": "default", "labels": {
                "sniffdog.io/probe": "walls", "app": "vcluster"}},
            "spec": {"restartPolicy": "Never", "containers": [{
                "name": "probe", "image": PROBE_IMAGE, "command": ["/bin/sh", "-c", script],
                "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}}}]}}


def read_probe(log: str, targets: list[tuple[str, str]]) -> tuple[bool | None, list[str]]:
    """(walls hold? None when the probe could not tell, what got through or why it could not tell)."""
    # one answer per line: a target's name holds spaces
    seen = dict(line.strip().rsplit("=", 1) for line in (log or "").splitlines() if "=" in line)
    if seen.get("dns") != "open":
        return None, ["the probe could not reach the sandbox's own DNS, so its other results mean nothing"]
    leaks = [label for label, _ in targets if seen.get(label) != "closed"]
    return (not leaks), leaks


# ── the copy ─────────────────────────────────────────────────────────────────

def _clean_meta(meta: dict, keep_labels: bool = True) -> dict:
    out = {"name": meta.get("name"), "namespace": meta.get("namespace")}
    if keep_labels and meta.get("labels"):
        out["labels"] = dict(meta["labels"])
    ann = {k: v for k, v in (meta.get("annotations") or {}).items()
           if not k.startswith(("kubectl.kubernetes.io/", "deployment.kubernetes.io/", "argocd.argoproj.io/",
                                "meta.helm.sh/"))}
    if ann:
        out["annotations"] = ann
    return out


def referenced(dep: dict) -> tuple[set[str], set[str]]:
    """(ConfigMap names, Secret names) the pod template refers to: volumes, envFrom, env valueFrom, pull secrets."""
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    cms, secs = set(), set()
    for v in pod.get("volumes") or []:
        if (v.get("configMap") or {}).get("name"):
            cms.add(v["configMap"]["name"])
        if (v.get("secret") or {}).get("secretName"):
            secs.add(v["secret"]["secretName"])
        for src in (v.get("projected") or {}).get("sources") or []:
            if (src.get("configMap") or {}).get("name"):
                cms.add(src["configMap"]["name"])
            if (src.get("secret") or {}).get("name"):
                secs.add(src["secret"]["name"])
    for c in (pod.get("containers") or []) + (pod.get("initContainers") or []):
        for ef in c.get("envFrom") or []:
            if (ef.get("configMapRef") or {}).get("name"):
                cms.add(ef["configMapRef"]["name"])
            if (ef.get("secretRef") or {}).get("name"):
                secs.add(ef["secretRef"]["name"])
        for e in c.get("env") or []:
            vf = e.get("valueFrom") or {}
            if (vf.get("configMapKeyRef") or {}).get("name"):
                cms.add(vf["configMapKeyRef"]["name"])
            if (vf.get("secretKeyRef") or {}).get("name"):
                secs.add(vf["secretKeyRef"]["name"])
    return cms, secs


def _all_containers(pod: dict) -> list[dict]:
    return (pod.get("initContainers") or []) + (pod.get("containers") or []) + (pod.get("ephemeralContainers") or [])


# what the Pod Security level "baseline" lets a container add
_HARMLESS = frozenset({"AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD", "NET_BIND_SERVICE", "SETFCAP", "SETGID",
                       "SETPCAP", "SETUID", "SYS_CHROOT"})


def copy_blockers(dep: dict) -> list[str]:
    """What this workload needs of its machine, in plain words; the namespace's security level has the last word (``walled_pod``)."""
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    problems = []
    if (dep.get("metadata") or {}).get("namespace") == "kube-system":
        problems.append("it is a part of the cluster itself, and the virtual cluster has a kube-system of its own")
    if pod.get("hostNetwork"):
        problems.append("it uses hostNetwork: its copy would sit on the node's network, outside the walls")
    if pod.get("hostPID") or pod.get("hostIPC"):
        problems.append("it shares the node's processes or IPC, which a sandbox cannot wall off")
    for c in _all_containers(pod):
        sec = c.get("securityContext") or {}
        added = sorted({str(x).upper().removeprefix("CAP_") for x in (sec.get("capabilities") or {}).get("add") or []} - _HARMLESS)
        if sec.get("privileged"):
            problems.append(f"container {c.get('name')} is privileged: it could step over the walls")
        elif added:
            problems.append(f"container {c.get('name')} has rights on its machine ({', '.join(added)}), which could take it over the walls")
        if c.get("volumeDevices"):
            problems.append(f"container {c.get('name')} works on a raw disk, and a sandbox has none")
    return problems


def walled_pod(body: dict) -> dict:
    """The pod of a copy, to ask the real API server beforehand whether the sandbox's namespace lets it in (``dryRun``)."""
    pod = copy.deepcopy(body["spec"]["template"].get("spec") or {})
    pod.pop("serviceAccountName", None)  # they exist inside only
    pod.pop("serviceAccount", None)
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "sniffdog-may-this-run"}, "spec": pod}


def _whose(kind: str, volume: dict) -> str:
    """The storage behind a volume, for a person."""
    at = volume.get(kind) or {}
    if kind == "persistentVolumeClaim":
        return f"claim {at.get('claimName')}"
    if kind == "hostPath":
        return f"folder {at.get('path')} of its machine"
    if kind == "ephemeral":
        return "a disk of its own"
    return kind + (f" {at['server']}:{at.get('path', '')}" if at.get("server") else f" {at['driver']}" if at.get("driver") else "")


def deployment_copy(dep: dict) -> tuple[dict, list[str]]:
    """(the Deployment as it should be created in the sandbox, notes on what was changed to make it fit)."""
    notes = []
    meta, spec = dep.get("metadata") or {}, copy.deepcopy(dep.get("spec") or {})
    spec["replicas"] = 1
    spec.pop("paused", None)
    template = spec.setdefault("template", {})
    pod = template.setdefault("spec", {})
    if ((template.get("metadata") or {}).get("annotations") or {}).pop(_SECOND_NETWORK, None):
        notes.append("its second network is left out: the walls are on the first one only")
    for v in pod.get("volumes") or []:
        kind = next((k for k in v if k != "name"), "emptyDir")
        if kind in _OWN_VOLUMES:
            continue
        notes.append(f"volume {v.get('name')} ({_whose(kind, v)}) is an empty folder in the sandbox: its data is not copied")
        v.pop(kind)
        v["emptyDir"] = {}
    for c in _all_containers(pod):
        for p in c.get("ports") or []:
            if p.pop("hostPort", None):
                notes.append(f"container {c.get('name')}: hostPort removed")
    if pod.pop("priorityClassName", None):
        notes.append("it has no priority in the sandbox, so it never pushes other pods off a machine")
    for name in ("nodeName", "priority", "preemptionPolicy", "imagePullSecrets"):  # pull secrets: see pull_secrets
        pod.pop(name, None)
    if any((pod.get("affinity") or {}).pop(name, None) for name in ("podAffinity", "podAntiAffinity")):
        notes.append("its rules about standing next to or away from other pods are left out: those pods are not in the sandbox")
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": _clean_meta(meta), "spec": spec}, notes


def pull_secrets(dep: dict) -> list[str]:
    """The Secrets with which its images are pulled. They stay outside of the virtual cluster, where its pods use them and nobody
    inside can read them."""
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    return [s["name"] for s in pod.get("imagePullSecrets") or [] if s.get("name")]


def pull_secret_copy(sec: dict, sid: str) -> dict:
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": f"pull-{(sec.get('metadata') or {}).get('name')}"[:63].rstrip("-."),
                                                               "labels": {SANDBOX_LABEL: sid, **MANAGED}},
            "type": sec.get("type") or "kubernetes.io/dockerconfigjson", "data": dict(sec.get("data") or {})}


def service_account(dep: dict) -> dict | None:
    """The account its pods run as, for the virtual cluster, which lets no pod in without it: the name and nothing it may do."""
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    name = pod.get("serviceAccountName") or pod.get("serviceAccount") or "default"
    return None if name == "default" else {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": name}}


def service_copy(svc: dict) -> dict:
    spec = copy.deepcopy(svc.get("spec") or {})
    for k in ("clusterIP", "clusterIPs", "healthCheckNodePort", "loadBalancerIP", "externalIPs", "ipFamilies",
              "ipFamilyPolicy", "loadBalancerSourceRanges", "externalTrafficPolicy", "internalTrafficPolicy"):
        spec.pop(k, None)
    if spec.get("type") in ("LoadBalancer", "NodePort"):
        spec["type"] = "ClusterIP"  # nothing outside the sandbox should be able to reach it
    for p in spec.get("ports") or []:
        p.pop("nodePort", None)
    return {"apiVersion": "v1", "kind": "Service", "metadata": _clean_meta(svc.get("metadata") or {}), "spec": spec}


def configmap_copy(cm: dict) -> dict:
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": _clean_meta(cm.get("metadata") or {}),
            "data": dict(cm.get("data") or {}), **({"binaryData": dict(cm["binaryData"])} if cm.get("binaryData")
                                                   else {})}


def secret_copy(sec: dict, with_values: bool) -> dict:
    """The Secret with its values (a person asked), or the same keys with a placeholder (the default)."""
    data = dict(sec.get("data") or {})
    if not with_values:
        import base64

        filler = base64.b64encode(PLACEHOLDER.encode()).decode()
        data = {k: filler for k in data}
    typ = sec.get("type") or "Opaque"
    if not with_values and typ == "kubernetes.io/dockerconfigjson":
        import base64

        data = {".dockerconfigjson": base64.b64encode(b'{"auths":{}}').decode()}
    return {"apiVersion": "v1", "kind": "Secret", "metadata": _clean_meta(sec.get("metadata") or {}),
            "type": typ, "data": data}


def selecting(services: list[dict], dep: dict) -> list[dict]:
    labels = (((dep.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    out = []
    for s in services:
        sel = (s.get("spec") or {}).get("selector") or {}
        if sel and all(labels.get(k) == v for k, v in sel.items()):
            out.append(s)
    return out


# ── what changed in the sandbox ──────────────────────────────────────────────

def _containers(dep: dict) -> dict[str, dict]:
    pod = ((dep.get("spec") or {}).get("template") or {}).get("spec") or {}
    return {c.get("name", ""): c for c in pod.get("containers") or []}


def _env(c: dict) -> dict[str, dict]:
    return {e.get("name", ""): e for e in c.get("env") or []}


def diff(original: dict, sandbox: dict) -> tuple[list[dict], list[str], list[str]]:
    """(referee change list, what changed in words without env values, what changed but cannot be submitted)."""
    patches, words, unsupported = [], [], []
    oc, sc = _containers(original), _containers(sandbox)
    for name in sorted(set(oc) | set(sc)):
        o, s = oc.get(name), sc.get(name)
        if o is None or s is None:
            unsupported.append(f"container {name} {'added' if o is None else 'removed'}")
            continue
        patch: dict = {"container": name}
        if o.get("image") != s.get("image"):
            patch["image"] = s.get("image")
            words.append(f"{name}: image {o.get('image')} → {s.get('image')}")
        oe, se = _env(o), _env(s)
        env: dict = {}
        for k in sorted(set(oe) | set(se)):
            a, b = oe.get(k), se.get(k)
            if a == b:
                continue
            if b is None:
                env[k] = None
                words.append(f"{name}: env {k} removed")
            elif "valueFrom" in b:
                unsupported.append(f"{name}: env {k} now comes from a reference (only plain values can be submitted)")
            else:
                env[k] = str(b.get("value", ""))
                words.append(f"{name}: env {k} {'added' if a is None else 'changed'}")
        if env:
            patch["env"] = env
        res: dict = {}
        for part in ("limits", "requests"):
            ol = (o.get("resources") or {}).get(part) or {}
            sl = (s.get("resources") or {}).get(part) or {}
            for r in ("cpu", "memory"):
                if sl.get(r) and ol.get(r) != sl.get(r):
                    res.setdefault(part, {})[r] = str(sl[r])
                    words.append(f"{name}: {r} {part[:-1]} {ol.get(r) or 'none'} → {sl[r]}")
                elif ol.get(r) and not sl.get(r):
                    unsupported.append(f"{name}: {r} {part[:-1]} removed (a removal cannot be submitted)")
            extra = set(sl) - {"cpu", "memory"}
            if any(ol.get(k) != sl.get(k) for k in extra):
                unsupported.append(f"{name}: {part} other than cpu/memory changed")
        if res:
            patch["resources"] = res
        for part in ("command", "args", "livenessProbe", "readinessProbe", "startupProbe", "volumeMounts", "ports",
                     "envFrom", "securityContext"):
            if o.get(part) != s.get(part):
                unsupported.append(f"{name}: {part} changed")
        if len(patch) > 1:
            patches.append(patch)
    op = ((original.get("spec") or {}).get("template") or {}).get("spec") or {}
    sp = ((sandbox.get("spec") or {}).get("template") or {}).get("spec") or {}
    for part in ("volumes", "initContainers", "serviceAccountName", "nodeSelector", "tolerations", "affinity"):
        if op.get(part) != sp.get(part):
            unsupported.append(f"pod {part} changed")
    return patches, words, unsupported


# ── records on this machine ──────────────────────────────────────────────────

def store_dir() -> Path:
    from sniffdog import backends

    return Path(backends.HOME) / "sandboxes"


def kubeconfig_path(sid: str) -> Path:
    return store_dir() / f"{sid}.kubeconfig"


def _path(sid: str) -> Path:
    if not re.fullmatch(r"sbx-[a-z0-9]{3,12}", sid or ""):
        raise ValueError(f"'{sid}' is not a sandbox id (they look like sbx-k3m9)")
    return store_dir() / f"{sid}.json"


def save(rec: dict) -> None:
    p = _path(rec["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=1, default=str), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def load(sid: str) -> dict | None:
    try:
        return json.loads(_path(sid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def all_records() -> list[dict]:
    d = store_dir()
    if not d.is_dir():
        return []
    out = []
    for p in d.glob("sbx-*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: r.get("created") or 0, reverse=True)


def remove_record(sid: str) -> None:
    for p in (_path(sid), kubeconfig_path(sid)):
        try:
            p.unlink()
        except OSError:
            pass


def held_up(namespace: dict) -> str:
    """What keeps a namespace that is being deleted from going, in Kubernetes' own words; "" when it does not say."""
    said = [c.get("message") or "" for c in (namespace.get("status") or {}).get("conditions") or []
            if c.get("status") == "True" and c.get("type") in (
                "NamespaceDeletionDiscoveryFailure", "NamespaceDeletionGroupVersionParsingFailure", "NamespaceDeletionContentFailure",
                "NamespaceContentRemaining", "NamespaceFinalizersRemaining")]
    return "; ".join(dict.fromkeys(" ".join(x.split()) for x in said if x))[:400]


def expired_elsewhere(namespaces: list[dict], here: set[str], now: float) -> list[str]:
    """The ids of sandboxes whose time is up and that this machine knows nothing about: a teammate's, or of a laptop that is gone."""
    out = []
    for ns in namespaces:
        meta = ns.get("metadata") or {}
        sid = (meta.get("labels") or {}).get(SANDBOX_LABEL) or ""
        if meta.get("deletionTimestamp") or sid in here or meta.get("name") != f"sniffdog-{sid}":
            continue
        try:
            ends = _dt.datetime.fromisoformat((meta.get("annotations") or {})[EXPIRES]).timestamp()
        except (KeyError, ValueError):
            continue
        if ends < now:
            out.append(sid)
    return sorted(out)


def live(rec: dict, now: float | None = None) -> bool:
    return rec.get("status") == "ready" and (now or time.time()) < (rec.get("expires") or 0)


def _iso(t: float) -> str:
    return _dt.datetime.fromtimestamp(t, _dt.timezone.utc).isoformat(timespec="seconds")


def kubeconfig(raw: dict, sid: str, port: int, token: str = "") -> dict:
    """The vCluster's kubeconfig, pointed at the local port-forward and renamed to the sandbox's context. With a token it is the
    one of the account that may work in the sandbox; without, the virtual cluster's admin."""
    cfg = copy.deepcopy(raw)
    ctx = names(sid)["context"]
    for c in cfg.get("clusters") or []:
        c["name"] = ctx
        c.setdefault("cluster", {})["server"] = f"https://127.0.0.1:{port}"
    for u in cfg.get("users") or []:
        u["name"] = ctx
        if token:
            u["user"] = {"token": token}
    cfg["contexts"] = [{"name": ctx, "context": {"cluster": ctx, "user": ctx}}]
    cfg["current-context"] = ctx
    return cfg
