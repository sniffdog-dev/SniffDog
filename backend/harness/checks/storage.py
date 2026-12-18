"""Storage checks: claims that cannot bind, volumes that cannot attach or mount, CSI drivers that are missing or down,
volumes running out of space, failed resizes, and pods waiting for a ConfigMap or Secret that does not exist.

Secrets are never read. What a missing Secret looks like comes only from pod status and event text.
"""

from __future__ import annotations

import re
from collections import defaultdict

from ..casualties import ts
from .base import Finding, Snapshot, check, condition, event_time, meta, name, namespace, ready, samples, spec, status
from .rollouts import NEW, Ix, cut, owners, plural, pod_ref, rollup, unready_since, when

_DEFAULT = ("storageclass.kubernetes.io/is-default-class", "storageclass.beta.kubernetes.io/is-default-class")
_UNITS = {
    "Ki": 1024,
    "Mi": 1024**2,
    "Gi": 1024**3,
    "Ti": 1024**4,
    "Pi": 1024**5,
    "Ei": 1024**6,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "P": 1e15,
    "E": 1e18,
    "m": 1e-3,
}
_QUOTA = re.compile(r"quota|limit ?exceeded|ResourceExhausted", re.I)
_MISSING_OBJECT = re.compile(r'(configmap|secret) "([^"]+)" not found', re.I)
_MISSING_KEY = re.compile(r"couldn't find key (\S+) in (ConfigMap|Secret) ([\w.-]+)/([\w.-]+)", re.I)
_NO_DRIVER = re.compile(r"driver name (\S+) not found in the list of registered CSI drivers")


def qty(text) -> float | None:
    """A Kubernetes quantity ("10Gi", "500M") in bytes, or None."""
    m = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]*)\s*", str(text or ""))
    if not m or (m.group(2) and m.group(2) not in _UNITS):
        return None
    try:
        return float(m.group(1)) * (_UNITS[m.group(2)] if m.group(2) else 1)
    except ValueError:
        return None


def ref(kind: str, o: dict) -> str:
    return f"{namespace(o)}/{kind.lower()}/{name(o)}" if namespace(o) else f"{kind.lower()}/{name(o)}"


def classes_of(snap: Snapshot) -> tuple[dict[str, dict], dict | None]:
    classes = {name(c): c for c in snap.get("storageclasses")}
    default = next(
        (c for c in classes.values() if any((meta(c).get("annotations") or {}).get(k) == "true" for k in _DEFAULT)),
        None,
    )
    return classes, default


def effective_class(claim: dict, classes: dict[str, dict], default: dict | None) -> dict | None:
    wanted = spec(claim).get("storageClassName")
    return default if wanted is None else classes.get(wanted)


def claims_used(snap: Snapshot) -> dict[tuple[str, str], list[dict]]:
    """(namespace, claim) -> pods that mount it and are not finished."""
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for p in snap.get("pods"):
        if status(p).get("phase") in ("Succeeded", "Failed"):
            continue
        for v in spec(p).get("volumes") or []:
            if claim := (v.get("persistentVolumeClaim") or {}).get("claimName"):
                out[(namespace(p), claim)].append(p)
            elif v.get("ephemeral"):
                out[(namespace(p), f"{name(p)}-{v.get('name')}")].append(p)
    return out


def _pvc_events(snap: Snapshot, *reasons: str) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        if (
            about.get("kind") == "PersistentVolumeClaim"
            and (not reasons or e.get("reason") in reasons)
            and event_time(e) >= snap.now - 3600
        ):
            out[(about.get("namespace") or "", about.get("name") or "")].append(e)
    for lst in out.values():
        lst.sort(key=event_time, reverse=True)
    return out


def _fits(volume: dict, claim: dict, wanted_class: str) -> bool:
    """Whether an Available PersistentVolume could serve a static claim."""
    ref_ = spec(volume).get("claimRef") or {}
    if ref_ and (ref_.get("name"), ref_.get("namespace")) != (name(claim), namespace(claim)):
        return False
    have, need = (
        qty((spec(volume).get("capacity") or {}).get("storage")),
        qty(((spec(claim).get("resources") or {}).get("requests") or {}).get("storage")),
    )
    return (spec(volume).get("storageClassName") or "") == wanted_class and (
        need is None or have is None or have >= need
    )


# ── claims that cannot bind ──────────────────────────────────────────────────


@check("storage", needs=("persistentvolumeclaims", "storageclasses"), rank=20)
def pvc_pending(snap: Snapshot):
    """PersistentVolumeClaims Pending for more than 5 minutes, by cause. Waiting for the first consumer is normal."""
    classes, default = classes_of(snap)
    used = claims_used(snap)
    events = _pvc_events(snap, "ProvisioningFailed", "ExternalProvisioning")
    flagged = _csi(snap)[1]
    hits = []
    for c in snap.get("persistentvolumeclaims"):
        if status(c).get("phase") != "Pending" or snap.now - (when(c) or snap.now) < NEW:
            continue
        key = (namespace(c), name(c))
        wanted = spec(c).get("storageClassName")
        cls = effective_class(c, classes, default)
        consumers = used.get(key, [])
        msgs = [e.get("message") or "" for e in events.get(key, [])]
        failed = [e for e in events.get(key, []) if e.get("reason") == "ProvisioningFailed"]
        waiting = [e for e in events.get(key, []) if e.get("reason") == "ExternalProvisioning"]
        prov = (cls or {}).get("provisioner") or ""
        kind, why, step, line = "", "", "", ""
        if wanted == "" or (wanted is None and default is None) or prov == "kubernetes.io/no-provisioner":
            if "persistentvolumes" not in snap.objects or (cls is not None and not consumers):
                continue
            pvs = [v for v in snap.get("persistentvolumes") if status(v).get("phase") == "Available"]
            if any(_fits(v, c, "" if cls is None else name(cls)) for v in pvs):
                continue
            if wanted is None and default is None:
                kind, why = "nodefault", "the cluster has no default StorageClass and the claim names none"
                step = (
                    "Set storageClassName on the claim, or mark one class as the default with the annotation "
                    'storageclass.kubernetes.io/is-default-class: "true".'
                )
            else:
                kind, why = "static", "no available PersistentVolume matches it"
                step = (
                    "Create a PersistentVolume of that class and size, or give the claim a class that provisions "
                    "volumes."
                )
        elif cls is None:
            kind, why = "noclass", f"StorageClass {wanted} does not exist"
            names = ", ".join(sorted(classes)[:5]) or "none"
            step = f"Create StorageClass {wanted}, or point the claim at one that exists (here: {names})."
        elif cls.get("volumeBindingMode") == "WaitForFirstConsumer" and not consumers:
            continue
        elif failed:
            msg = failed[0].get("message") or ""
            kind = "quota" if _QUOTA.search(msg) else "provfail"
            why = (
                "a quota refuses the volume"
                if kind == "quota"
                else f"provisioning with StorageClass {name(cls)} is failing"
            )
            step = (
                "Free up or raise the quota that the message names, then the provisioner retries by itself."
                if kind == "quota"
                else "Fix the error the provisioner reports (often cloud permissions or an invalid parameter)."
            )
            line = cut(msg)
        elif waiting and snap.now - (when(c) or snap.now) >= 600 and prov not in flagged:
            kind, why = "waiting", f"the provisioner {prov} has not created the volume"
            step = f"Read the log of the {prov} controller: it is running but not acting on this claim."
            line = cut(msgs[0])
        else:
            continue
        in_use = bool(consumers)
        r = ref("PersistentVolumeClaim", c)
        hits.append(
            (
                f"{kind}/{name(cls) if cls else wanted}",
                f"are Pending: {why}",
                Finding(
                    "pvc_pending",
                    "storage",
                    "broken" if in_use else "notice",
                    r,
                    f"PersistentVolumeClaim {namespace(c)}/{name(c)} is Pending: {why}",
                    ("A pod is waiting for it. " if in_use else "No pod uses it yet. ")
                    + {
                        "noclass": "The claim cannot bind to a class that is not there.",
                        "nodefault": "Without a class the claim can only bind to a pre-created volume.",
                        "static": "A claim without a provisioner only binds to a volume that already exists.",
                        "provfail": "The provisioner tried and reported an error.",
                        "quota": "The provisioner or the cloud refused to create it because a quota is used up.",
                        "waiting": "The provisioner was asked to create the volume and never answered.",
                    }[kind],
                    step,
                    f"kubectl -n {namespace(c)} describe pvc {name(c)}",
                    [f"phase Pending for {int((snap.now - (when(c) or snap.now)) // 60)} min"]
                    + ([line] if line else []),
                    when(c),
                    affects=len(consumers),
                    namespaces=[namespace(c)],
                    covers={pod_ref(p) for p in consumers},
                ),
            )
        )
    return rollup(hits, "PersistentVolumeClaims")


@check("storage", needs=("persistentvolumeclaims",), rank=20)
def pvc_lost(snap: Snapshot):
    """Claims whose volume was deleted from under them."""
    used = claims_used(snap)
    hits = []
    for c in snap.get("persistentvolumeclaims"):
        if status(c).get("phase") != "Lost":
            continue
        pods = used.get((namespace(c), name(c)), [])
        vol = spec(c).get("volumeName") or "its volume"
        hits.append(
            (
                "lost",
                "are Lost: their volumes no longer exist",
                Finding(
                    "pvc_lost",
                    "storage",
                    "broken" if pods else "at_risk",
                    ref("PersistentVolumeClaim", c),
                    (
                        f"PersistentVolumeClaim {namespace(c)}/{name(c)} is Lost: the volume it was bound to ({vol}) "
                        f"no longer exists"
                    ),
                    "The PersistentVolume behind the claim was deleted (or its cloud disk was), so whatever was on it "
                    "is "
                    "unreachable from the cluster." + (f" {plural(len(pods), 'pod')} still use it." if pods else ""),
                    (
                        "Restore the volume from a snapshot or backup and recreate the claim; deleting a Lost claim "
                        "does not bring the data back."
                    ),
                    f"kubectl -n {namespace(c)} describe pvc {name(c)}",
                    [f"phase Lost, volumeName {vol}"],
                    when(c),
                    affects=len(pods),
                    namespaces=[namespace(c)],
                    covers={pod_ref(p) for p in pods},
                ),
            )
        )
    return rollup(hits, "PersistentVolumeClaims")


@check("storage", needs=("persistentvolumes", "persistentvolumeclaims", "pods"), rank=20)
def pv_released_still_needed(snap: Snapshot):
    """Released or Failed volumes that a claim or a pod still waits for. Released ones nobody needs are left alone."""
    claims = {(namespace(c), name(c)): c for c in snap.get("persistentvolumeclaims")}
    classes, default = classes_of(snap)
    used = claims_used(snap)
    hits = []
    for v in snap.get("persistentvolumes"):
        phase = status(v).get("phase")
        cr = spec(v).get("claimRef") or {}
        key = (cr.get("namespace") or "", cr.get("name") or "")
        if phase not in ("Released", "Failed") or not key[1]:
            continue
        new = claims.get(key)
        waiting = used.get(key, [])
        if new is not None:
            cls = effective_class(new, classes, default)
            # a claim that gets a fresh volume from a provisioner does not wait for this one
            dynamic = cls is not None and (cls.get("provisioner") or "") not in ("", "kubernetes.io/no-provisioner")
            if status(new).get("phase") != "Pending" or snap.now - (when(new) or snap.now) < NEW or dynamic:
                continue
        elif not [p for p in waiting if snap.now - (when(p) or snap.now) >= NEW]:
            continue
        what = f"{key[0]}/{key[1]}"
        cause = (
            "Its old claim was deleted. A Released volume keeps its data but is not offered to a new claim, even one "
            "with the same name, until its claimRef is cleared."
            if phase == "Released"
            else f"Reclaiming it failed: {status(v).get('message') or 'no message'}."
        )
        hits.append(
            (
                phase,
                f"are {phase} but still needed",
                Finding(
                    "pv_released_still_needed",
                    "storage",
                    "broken",
                    f"persistentvolume/{name(v)}",
                    f"PersistentVolume {name(v)} is {phase} but {what} still needs a volume",
                    cause,
                    "If its data should be reused, clear spec.claimRef on the volume so the waiting claim can bind; "
                    "otherwise "
                    "restore from a backup."
                    if phase == "Released"
                    else "Fix what blocks the reclaim (often the cloud disk is "
                    "attached or gone), then delete the volume or recreate the claim.",
                    f"kubectl get pv {name(v)} -o yaml",
                    [f"claimRef {what}", f"phase {phase}"],
                    affects=len(waiting),
                    namespaces=[key[0]],
                    covers={pod_ref(p) for p in waiting},
                ),
            )
        )
    return rollup(hits, "PersistentVolumes")


# ── attach and mount failures ────────────────────────────────────────────────


def _classify_mount(reason: str, msg: str) -> tuple[str, int] | None:
    """(kind, priority) for one mount or attach event; None for those other checks own."""
    if _MISSING_OBJECT.search(msg) or _MISSING_KEY.search(msg) or _NO_DRIVER.search(msg):
        return None
    if "Multi-Attach" in msg:
        return "multi", 0
    if reason == "FailedAttachVolume" or "AttachVolume.Attach failed" in msg:
        if re.search(r"limit|maximum number|ResourceExhausted", msg, re.I):
            return "attach-limit", 1
        if re.search(r"not ?found|does not exist", msg, re.I):
            return "attach-missing", 1
        if re.search(r"zone", msg, re.I):
            return "attach-zone", 1
        return "attach", 2
    if re.search(r"wrong fs type|bad superblock|fsck|Structure needs cleaning", msg, re.I):
        return "mount-fs", 1
    if (
        re.search(r"access denied|permission denied|timed out|No route|refused|mount\.nfs|mount failed", msg, re.I)
        and "waiting for the condition" not in msg
    ):
        return "mount-remote", 1
    if "Unable to attach or mount volumes" in msg or "waiting for the condition" in msg:
        return "timeout", 4
    return "mount", 3


_MOUNT_WORDS = {
    "attach-limit": (
        "the node has reached its limit of attached volumes",
        "Move the pod to another node (or add nodes), or use fewer volumes per node.",
    ),
    "attach-missing": (
        "the cloud volume cannot be found",
        "Check that the volume still exists in the cloud and that the PersistentVolume points at the right id.",
    ),
    "attach-zone": (
        "the volume is in another zone than the node",
        "Schedule the pod in the volume's zone (a zonal volume cannot follow it).",
    ),
    "attach": (
        "the attach call fails",
        "Read the attach error in the events; it usually names a cloud permission or state.",
    ),
    "mount-remote": (
        "the mount command failed",
        "Check that the storage server is reachable from the node and allows it (export rules, firewall, credentials).",
    ),
    "mount-fs": (
        "the filesystem on the volume is damaged or of another type",
        "Check the volume's filesystem from a node or a rescue pod; do not delete the volume.",
    ),
    "mount": ("the mount fails", "Read the mount error in the events."),
    "timeout": (
        "the kubelet waited for the volume and gave up",
        "Look for an earlier FailedAttachVolume or FailedMount event on the pod: it holds the real error.",
    ),
}


@check("storage", needs=("pods", "events"), rank=25)
def volume_mount_failures(snap: Snapshot):
    """Pods that cannot get a volume: Multi-Attach (naming the node that holds it), attach limits, mount errors."""
    pods = {(namespace(p), name(p)): p for p in snap.get("pods")}
    claims = {(namespace(c), name(c)): c for c in snap.get("persistentvolumeclaims")}
    nodes = {name(n): n for n in snap.get("nodes")}
    used = claims_used(snap)
    best: dict[tuple[str, str], tuple[int, str, str, float]] = {}
    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        key = (about.get("namespace") or "", about.get("name") or "")
        p = pods.get(key)
        at = event_time(e)
        if (
            about.get("kind") != "Pod"
            or e.get("reason") not in ("FailedMount", "FailedAttachVolume", "FailedMapVolume")
            or p is None
            or at < snap.now - 1800
            or ready(p)
            or meta(p).get("deletionTimestamp")
            or status(p).get("phase") != "Pending"  # a pod waiting on a volume never gets to Running
            or snap.now - (when(p) or snap.now) < NEW
        ):
            continue
        cls = _classify_mount(e.get("reason"), e.get("message") or "")
        if cls and (key not in best or cls[1] < best[key][0]):
            best[key] = (cls[1], cls[0], e.get("message") or "", at)
    hits = []
    groups: dict[str, list[tuple[tuple[str, str], str, float]]] = defaultdict(list)
    for key, (_, kind, msg, at) in best.items():
        if kind != "multi":
            groups[kind].append((key, msg, at))
            continue
        pvname = (re.search(r'volume "([^"]+)"', msg) or [None, ""])[1]
        mine = pods[key]
        claim_names = [
            c
            for (ns, c), ps in used.items()
            if ns == key[0] and mine in ps and spec(claims.get((ns, c)) or {}).get("volumeName") == pvname
        ]
        holders: dict[str, list[str]] = defaultdict(list)
        for va in snap.get("volumeattachments"):
            if (
                (spec(va).get("source") or {}).get("persistentVolumeName") == pvname
                and status(va).get("attached")
                and spec(va).get("nodeName") != spec(mine).get("nodeName")
            ):
                holders[spec(va).get("nodeName")]
        for c in claim_names:
            for other in used.get((key[0], c), []):
                if other is not mine and spec(other).get("nodeName") != spec(mine).get("nodeName"):
                    holders[spec(other).get("nodeName") or ""].append(f"{namespace(other)}/{name(other)}")
        for m in re.finditer(r"used by pod\(s\) ([\w., -]+)", msg):
            for pn in re.split(r"[ ,]+", m.group(1).strip()):
                other = pods.get((key[0], pn))
                if other and spec(other).get("nodeName") != spec(mine).get("nodeName"):
                    holders[spec(other).get("nodeName") or ""].append(f"{namespace(other)}/{name(other)}")
        holders.pop("", None)
        node_name = next(iter(holders), "")
        holder_ready = condition(nodes.get(node_name) or {}, "Ready") if node_name in nodes else {}
        down = bool(holder_ready) and holder_ready.get("status") != "True"
        down_for = snap.now - (ts(holder_ready.get("lastTransitionTime")) or snap.now) if down else 0
        dead = down and down_for >= 300  # a node that has been silent for minutes, not seconds
        where = f"node {node_name}" if node_name else "another node"
        r = f"{key[0]}/pod/{key[1]}"
        hits.append(
            (
                node_name or "?",
                f"cannot get their volume: it is still attached to {where}",
                Finding(
                    "volume_mount_failures",
                    "storage",
                    "broken",
                    r,
                    (
                        f"Pod {key[0]}/{key[1]} cannot mount volume {pvname or 'its volume'}: it is still attached to "
                        f"{where}"
                    ),
                    "The volume can be attached to only one node at a time (ReadWriteOnce) and the previous "
                    "attachment has not "
                    "been released"
                    + (
                        f"; node {node_name} has been not Ready for {int(down_for // 60)} min, so it cannot detach the "
                        "volume"
                        if dead
                        else (
                            f"; node {node_name} went not Ready {int(down_for)} s ago and may come back"
                            if down
                            else (", because the pod using it is still running there" if holders.get(node_name) else "")
                        )
                    )
                    + ".",
                    (
                        "First confirm the machine is powered off or deleted (cloud console or hypervisor): if it is "
                        "still running it may still be writing to the volume. Then delete the Node object, or add the "
                        "taint node.kubernetes.io/out-of-service=nodeshutdown:NoExecute, so the attachment is released "
                        "and the volume moves within a few minutes."
                        if dead
                        else (
                            "Wait a few minutes to see whether the node recovers; it releases the volume by itself if "
                            "it does. Do not remove the node or its pods yet: it may still be writing to the volume."
                            if down
                            else "Stop or move the pod that still uses the volume, or let it finish terminating, and "
                            "the attach follows."
                        )
                    ),
                    f"kubectl get volumeattachment | grep {pvname}" if pvname else "kubectl get volumeattachment",
                    [cut(msg)]
                    + [
                        f"held by pod {h} on node {node_name}"
                        for h in list(dict.fromkeys(holders.get(node_name, [])))[:2]
                    ],
                    at,
                    affects=1,
                    namespaces=[key[0]],
                    covers={f"{key[0]}/pod/{key[1]}"},
                ),
            )
        )
    out = rollup(hits, "pods", limit=3)
    for kind, items in groups.items():
        what, step = _MOUNT_WORDS[kind]
        first_key, msg, _ = items[0]
        out.append(
            Finding(
                "volume_mount_failures",
                "storage",
                "broken",
                f"{first_key[0]}/pod/{first_key[1]}",
                f"{plural(len(items), 'pod')} cannot get {'its' if len(items) == 1 else 'their'} volume: {what}",
                f"The kubelet reports that {what}; the pods stay in ContainerCreating until it is fixed.",
                step,
                f"kubectl -n {first_key[0]} describe pod {first_key[1]}",
                [f"{k[0]}/{k[1]}: {cut(m, 160)}" for k, m, _ in items[:4]] if len(items) > 1 else [cut(msg)],
                min(a for _, _, a in items),
                affects=len(items),
                namespaces=sorted({k[0] for k, _, _ in items}),
                covers={f"{k[0]}/pod/{k[1]}" for k, _, _ in items},
            )
        )
    return out


@check("storage", needs=("volumeattachments",), rank=25)
def volume_attachment_errors(snap: Snapshot):
    """VolumeAttachments that cannot attach, cannot detach, or are stuck deleting."""
    hits = []
    used = claims_used(snap)
    claim_of = {spec(c).get("volumeName"): (namespace(c), name(c)) for c in snap.get("persistentvolumeclaims")}
    for v in snap.get("volumeattachments"):
        users = used.get(claim_of.get((spec(v).get("source") or {}).get("persistentVolumeName"), ("", "")), [])
        who = {"namespaces": sorted({namespace(p) for p in users}), "covers": {pod_ref(p) for p in users}}
        st = status(v)
        pvn = (spec(v).get("source") or {}).get("persistentVolumeName") or "its volume"
        node = spec(v).get("nodeName") or "a node"
        r = f"volumeattachment/{name(v)}"
        if (
            (st.get("attachError") or {}).get("message")
            and not st.get("attached")
            and snap.now - (when(v) or snap.now) >= NEW
        ):
            msg = st["attachError"]["message"]
            hits.append(
                (
                    "attach",
                    "cannot be attached",
                    Finding(
                        "volume_attachment_errors",
                        "storage",
                        "broken",
                        r,
                        f"Volume {pvn} cannot be attached to node {node}",
                        (
                            "The attach call to the storage backend keeps failing, so pods that need the volume cannot "
                            "start on that node."
                        ),
                        (
                            "Read the error: it usually names a cloud permission, a missing disk, or the node's attach "
                            "limit."
                        ),
                        f"kubectl describe volumeattachment {name(v)}",
                        [cut(msg)],
                        ts_of(st["attachError"].get("time")),
                        **who,
                    ),
                )
            )
        elif (st.get("detachError") or {}).get("message"):
            hits.append(
                (
                    "detach",
                    "cannot be detached",
                    Finding(
                        "volume_attachment_errors",
                        "storage",
                        "at_risk",
                        r,
                        f"Volume {pvn} cannot be detached from node {node}",
                        "While it stays attached, a pod that moves to another node fails with a Multi-Attach error.",
                        "Find why the detach fails (a dead node, or a cloud error in the message); the volume must be "
                        "released "
                        "before it can follow its pod.",
                        f"kubectl describe volumeattachment {name(v)}",
                        [cut(st["detachError"]["message"])],
                        ts_of(st["detachError"].get("time")),
                        **who,
                    ),
                )
            )
        elif meta(v).get("deletionTimestamp") and snap.now - (when(v, "deletionTimestamp") or snap.now) >= 600:
            hits.append(
                (
                    "stuck",
                    "are stuck detaching",
                    Finding(
                        "volume_attachment_errors",
                        "storage",
                        "at_risk",
                        r,
                        f"Volume {pvn} is stuck detaching from node {node}",
                        "The attachment has been deleting for more than 10 minutes, so its finalizer is not being "
                        "completed "
                        "(the CSI attacher is down or the node is gone).",
                        "Check that the driver's controller is running; if the node is gone, confirm the machine "
                        "is powered off or deleted, then delete the node object to release the attachment.",
                        f"kubectl describe volumeattachment {name(v)}",
                        [f"deleting since {meta(v).get('deletionTimestamp')}"],
                        when(v, "deletionTimestamp"),
                        **who,
                    ),
                )
            )
    return rollup(hits, "volumes")


def ts_of(text) -> float | None:
    from ..casualties import ts

    return ts(text)


# ── CSI drivers ──────────────────────────────────────────────────────────────


def _csi(snap: Snapshot) -> tuple[list[Finding], set[str]]:
    """(findings, drivers that are missing or whose controller is down) for the drivers the cluster's claims use."""
    classes, default = classes_of(snap)
    in_use: dict[str, list[dict]] = defaultdict(list)
    for c in snap.get("persistentvolumeclaims"):
        cls = effective_class(c, classes, default)
        if cls and (cls.get("provisioner") or "") and not cls["provisioner"].startswith("kubernetes.io/"):
            in_use[cls["provisioner"]].append(c)
    registered: dict[str, dict[str, dict]] = defaultdict(dict)  # driver -> node -> a pod that could not mount
    pods = {(namespace(p), name(p)): p for p in snap.get("pods")}
    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        m = _NO_DRIVER.search(e.get("message") or "")
        p = pods.get((about.get("namespace") or "", about.get("name") or ""))
        if (
            m
            and about.get("kind") == "Pod"
            and p is not None
            and not ready(p)
            and event_time(e) >= snap.now - 1800
            and spec(p).get("nodeName")
        ):
            registered[m.group(1)][spec(p)["nodeName"]] = p
    drivers = set(in_use) | set(registered)
    if not drivers:
        return [], set()
    texts = {}
    for p in snap.get("pods"):
        parts = [(v.get("hostPath") or {}).get("path") or "" for v in spec(p).get("volumes") or []]
        for c in (spec(p).get("containers") or []) + (spec(p).get("initContainers") or []):
            parts += [str(a) for a in (c.get("args") or []) + (c.get("command") or [])]
            parts += [str(e.get("value") or "") for e in c.get("env") or []]
        texts[id(p)] = " ".join(parts)
    nodes = {name(n): n for n in snap.get("nodes")}
    csid = {name(d) for d in snap.get("csidrivers")} if "csidrivers" in snap.objects else None
    used, refused = claims_used(snap), _pvc_events(snap, "ProvisioningFailed")
    ix = Ix(snap)
    findings: list[Finding] = []
    flagged: set[str] = set()
    for d in sorted(drivers):
        mine = [p for p in snap.get("pods") if d in texts[id(p)] and not meta(p).get("deletionTimestamp")]
        node_pods = [p for p in mine if any(o.get("kind") == "DaemonSet" for o in owners(p))]
        ctrl = [p for p in mine if p not in node_pods]

        def down(p: dict) -> bool:
            return not ready(p) and snap.now - unready_since(snap, p) >= NEW

        bad_nodes = {
            ix.pod_node(p): p
            for p in node_pods
            if down(p)
            and condition(
                nodes.get(ix.pod_node(p)) or {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}, "Ready"
            ).get("status")
            == "True"
        }
        ctrl_down = bool(ctrl) and all(down(p) for p in ctrl)
        reg = registered.get(d, {})
        # claims that are really waiting: Pending a while, and not just idle until a pod wants them
        pending = [
            c
            for c in in_use.get(d, [])
            if status(c).get("phase") == "Pending"
            and snap.now - (when(c) or snap.now) >= NEW
            and not (
                (effective_class(c, classes, default) or {}).get("volumeBindingMode") == "WaitForFirstConsumer"
                and not used.get((namespace(c), name(c)))
            )
            and not refused.get((namespace(c), name(c)))  # the provisioner answered, so something is there
        ]
        r = f"csidriver/{d}"
        # ExternalProvisioning is sent for every external provisioner, so it proves nothing: only a driver named like a
        # CSI driver, with a claim really waiting and nothing in the cluster that looks like it, is called missing
        if not mine and csid is not None and d not in csid and pending and "csi" in d:
            flagged.add(d)
            cls_names = sorted({spec(c).get("storageClassName") or name(default or {}) for c in in_use[d]})
            findings.append(
                Finding(
                    "csi_driver_unavailable",
                    "storage",
                    "broken",
                    r,
                    (
                        f"CSI driver {d} is not installed: volumes of StorageClass {', '.join(cls_names[:3])} "
                        f"cannot be created or attached"
                    ),
                    f"The StorageClass uses provisioner {d}, but there is no CSIDriver object for it and no pod that "
                    "looks like it in the cluster, so nothing can serve those claims.",
                    (
                        "Install the driver (its controller and its node plugin), or move the claims to a class "
                        "that has one."
                    ),
                    "kubectl get csidriver",
                    [f"{plural(len(in_use[d]), 'claim')} use it, {len(pending)} Pending"],
                    affects=len(in_use[d]),
                    covers={pod_ref(p) for c in pending for p in used.get((namespace(c), name(c)), [])},
                )
            )
            continue
        if ctrl_down:
            flagged.add(d)
        if not (ctrl_down or bad_nodes or reg):
            continue
        affected = sorted(set(bad_nodes) | set(reg))
        shown = ", ".join(affected[:3]) + (f" and {len(affected) - 3} more" if len(affected) > 3 else "")
        if ctrl_down and affected:
            title = f"CSI driver {d} is down: its controller and its node plugin on {shown} are not running"
        elif ctrl_down:
            title = f"CSI driver {d}'s controller is down, so volumes cannot be created, attached or resized"
        else:
            title = (
                f"CSI driver {d} is not working on {plural(len(affected), 'node')} ({shown}): volumes cannot be "
                f"mounted there"
            )
        causes = []
        if ctrl_down:
            causes.append(f"none of its {plural(len(ctrl), 'controller pod')} is ready")
        if affected:
            causes.append(
                f"its node plugin is not registered with the kubelet on {shown}"
                + (" (the plugin pod is not ready)" if bad_nodes else " (no healthy plugin pod there)")
            )
        sample = [f"{name(p)} on {n or '?'} is not ready" for n, p in list(bad_nodes.items())[:3]] + [
            f"{name(p)} on {n}: driver name {d} not found in the list of registered CSI drivers"
            for n, p in list(reg.items())[:2]
        ]
        pod_example = next(iter(bad_nodes.values()), None) or (ctrl[0] if ctrl_down else None)
        findings.append(
            Finding(
                "csi_driver_unavailable",
                "storage",
                "broken" if (ctrl_down or reg) else "at_risk",
                r,
                title,
                "; ".join(causes).capitalize() + ".",
                "Fix the driver's pods first (their logs and events say why they do not start); volumes work again "
                "once the "
                "plugin registers.",
                f"kubectl -n {namespace(pod_example)} describe pod {name(pod_example)}"
                if pod_example
                else "kubectl get csidriver",
                sample[:5],
                affects=len(in_use.get(d, [])),
                covers={pod_ref(p) for p in reg.values()},
            )
        )
    return findings, flagged


@check("storage", needs=("storageclasses", "persistentvolumeclaims", "pods"), rank=20)
def csi_driver_unavailable(snap: Snapshot):
    """A driver that a StorageClass in use needs but the cluster does not have, or whose pods are down."""
    return _csi(snap)[0]


# ── space and resizes ────────────────────────────────────────────────────────


@check("storage", metrics=("volume_free", "volume_inodes_free"), rank=30)
def volume_filling(snap: Snapshot):
    """Volumes nearly out of space or inodes, from the kubelet's volume metrics. No metrics: nothing is said."""
    claims = {(namespace(c), name(c)): c for c in snap.get("persistentvolumeclaims")}
    classes, default = classes_of(snap)
    used = claims_used(snap)
    out = []
    for metric, noun in (("volume_free", "space"), ("volume_inodes_free", "inodes")):
        tiers: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
        for labels, free in samples(snap, metric):
            ns, pvc_name = labels.get("namespace") or "", labels.get("persistentvolumeclaim") or ""
            sev = "broken" if free <= 0.02 else "at_risk" if free <= 0.10 else ""
            if sev and pvc_name:
                tiers[sev].append((free, ns, pvc_name))
        for sev, items in tiers.items():
            items.sort()
            free, ns, pvc_name = items[0]
            shown = f"{free * 100:.1f}%" if free < 0.01 else f"{free:.0%}"
            claim = claims.get((ns, pvc_name))
            cls = effective_class(claim, classes, default) if claim else None
            if noun == "inodes":
                step = "Delete files (many small ones use inodes) or move the data to a volume with more inodes."
            elif cls is not None and cls.get("allowVolumeExpansion"):
                step = (
                    f"Grow the claim: kubectl -n {ns} patch pvc {pvc_name} -p "
                    '\'{"spec":{"resources":{"requests":{"storage":"<larger size>"}}}}\'.'
                )
            elif cls is not None:
                step = (
                    f"StorageClass {name(cls)} does not allow expansion, so create a larger volume and copy the data, "
                    "or free space on this one."
                )
            else:
                step = "Free space on the volume or grow it if its StorageClass allows expansion."
            many = len(items) > 1
            out.append(
                Finding(
                    "volume_filling",
                    "storage",
                    sev,
                    f"{ns}/persistentvolumeclaim/{pvc_name}",
                    (
                        f"Volume {ns}/{pvc_name} is almost {'full' if noun == 'space' else 'out of inodes'}: {shown} "
                        f"{'of its space' if noun == 'space' else ''} left".replace("  ", " ")
                        if not many
                        else f"{len(items)} volumes are almost {'full' if noun == 'space' else 'out of inodes'}; the "
                        f"worst is "
                        f"{ns}/{pvc_name} with {shown} left"
                    ),
                    (
                        "Writes fail with 'no space left on device' once it reaches zero, which usually crashes "
                        "or hangs the app."
                    )
                    if noun == "space"
                    else "Creating a file fails with 'no space left on device' once the inodes run out, "
                    "even when there are free bytes.",
                    step,
                    f"kubectl -n {ns} get pvc {pvc_name}",
                    [f"{n}/{c}: {f * 100:.1f}% {noun} free" for f, n, c in items[:5]],
                    affects=len(items),
                    namespaces=sorted({n for _, n, _ in items}),
                    covers={pod_ref(p) for _, n, c in items for p in used.get((n, c), [])},
                )
            )
    return out


@check("storage", needs=("persistentvolumeclaims",), rank=30)
def pvc_resize_failed(snap: Snapshot):
    """Claims whose size was raised but never reached: a failed resize, or a filesystem resize waiting for a restart."""
    events = _pvc_events(snap, "VolumeResizeFailed", "FileSystemResizeFailed")
    used = claims_used(snap)
    hits = []
    for c in snap.get("persistentvolumeclaims"):
        want = qty(((spec(c).get("resources") or {}).get("requests") or {}).get("storage"))
        have = qty((status(c).get("capacity") or {}).get("storage"))
        if status(c).get("phase") != "Bound" or not want or not have or want <= have:
            continue
        key = (namespace(c), name(c))
        failure = next(
            (
                x
                for x in status(c).get("conditions") or []
                if x.get("type") in ("ControllerResizeError", "NodeResizeError") and x.get("status") == "True"
            ),
            None,
        )
        evs = events.get(key, [])
        allocated = str((status(c).get("allocatedResourceStatuses") or {}).get("storage") or "")
        r = ref("PersistentVolumeClaim", c)
        size = (
            f"from {(status(c).get('capacity') or {}).get('storage')} to {spec(c)['resources']['requests']['storage']}"
        )
        if failure or evs or allocated.endswith("Failed"):
            msg = (failure or {}).get("message") or (evs[0].get("message") if evs else "") or allocated
            hits.append(
                (
                    "failed",
                    "could not be resized",
                    Finding(
                        "pvc_resize_failed",
                        "storage",
                        "at_risk",
                        r,
                        f"Volume {namespace(c)}/{name(c)} could not be resized {size}",
                        (
                            "The volume still works at its old size, but it is not growing: the driver or the cloud "
                            "refused the resize."
                        ),
                        (
                            "Read the resize error; if the cloud is rate-limiting or at a quota, retry later or "
                            "raise the limit."
                        ),
                        f"kubectl -n {namespace(c)} describe pvc {name(c)}",
                        [cut(msg)],
                        when(c),
                        namespaces=[namespace(c)],
                        covers={pod_ref(p) for p in used.get(key, [])},
                    ),
                )
            )
            continue
        pend = condition(c, "FileSystemResizePending")
        since = ts_of(pend.get("lastTransitionTime"))
        if pend.get("status") == "True" and since and snap.now - since >= 1800:
            hits.append(
                (
                    "fs",
                    "are waiting to finish growing",
                    Finding(
                        "pvc_resize_failed",
                        "storage",
                        "notice",
                        r,
                        f"Volume {namespace(c)}/{name(c)} is waiting {size} for its filesystem to grow",
                        "The disk is bigger, but the filesystem only grows when the pod that mounts it restarts "
                        "(older drivers) "
                        f"and it has been waiting {int((snap.now - since) // 60)} min.",
                        "Restart the pod that uses it so the filesystem is resized.",
                        f"kubectl -n {namespace(c)} describe pvc {name(c)}",
                        [f"FileSystemResizePending since {pend.get('lastTransitionTime')}"],
                        since,
                        namespaces=[namespace(c)],
                        covers={pod_ref(p) for p in used.get(key, [])},
                    ),
                )
            )
    return rollup(hits, "volumes")


# ── missing ConfigMaps and Secrets ───────────────────────────────────────────


@check("storage", needs=("pods",), rank=20)
def pods_waiting_for_config(snap: Snapshot):
    """Pods that cannot start because a ConfigMap, a Secret or one of their keys does not exist. Only pod status and
    event text are read."""
    pods = {(namespace(p), name(p)): p for p in snap.get("pods")}
    texts: dict[tuple[str, str], list[str]] = defaultdict(list)
    for key, p in pods.items():
        for cs in (status(p).get("initContainerStatuses") or []) + (status(p).get("containerStatuses") or []):
            w = (cs.get("state") or {}).get("waiting") or {}
            if w.get("reason") in ("CreateContainerConfigError", "CreateContainerError"):
                texts[key].append(w.get("message") or "")
    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        key = (about.get("namespace") or "", about.get("name") or "")
        if (
            about.get("kind") == "Pod"
            and key in pods
            and e.get("reason") in ("FailedMount", "Failed")
            and event_time(e) >= snap.now - 1800
            and status(pods[key]).get("phase") == "Pending"
        ):
            texts[key].append(e.get("message") or "")
    wanted: dict[tuple[str, str, str, str], dict[str, str]] = defaultdict(
        dict
    )  # (ns, kind, object, key) -> pod -> line
    for key, msgs in texts.items():
        p = pods[key]
        if (
            ready(p)
            or meta(p).get("deletionTimestamp")
            or status(p).get("phase") in ("Succeeded", "Failed")
            or snap.now - (when(p) or snap.now) < NEW
        ):
            continue
        for msg in msgs:
            if m := _MISSING_KEY.search(msg):
                wanted[(m.group(3), m.group(2).title().replace("Configmap", "ConfigMap"), m.group(4), m.group(1))][
                    pod_ref(p)
                ] = msg
            elif m := _MISSING_OBJECT.search(msg):
                kind = "ConfigMap" if m.group(1).lower() == "configmap" else "Secret"
                wanted[(key[0], kind, m.group(2), "")][pod_ref(p)] = msg
    hits = []
    for (ns, kind, obj, k), pod_lines in wanted.items():
        n = len(pod_lines)
        first_ns, _, first = next(iter(pod_lines)).split("/")
        what = f"{kind} {ns}/{obj} " + (f"has no key {k}" if k else "does not exist")
        cmd = (
            f"kubectl -n {ns} get configmap {obj}"
            if kind == "ConfigMap"
            else f"kubectl -n {first_ns} describe pod {first}"
        )
        hits.append(
            (
                kind,
                "wait for config that is not there",
                Finding(
                    "pods_waiting_for_config",
                    "storage",
                    "broken",
                    f"{ns}/{kind.lower()}/{obj}",
                    f"{what}: {plural(n, 'pod')} cannot start without it",
                    f"The pods' own status and events say the {kind} "
                    + ("lacks that key" if k else "is not found")
                    + "; likely it was never created, was created in another namespace, or the name is misspelled.",
                    (
                        f"Add the key {k} to the {kind}, or fix the name the workload uses."
                        if k
                        else f"Create the {kind} in namespace {ns} (check the tool that should create it, such as "
                        f"Helm or an external "
                        "secrets operator) or fix the name the workload uses."
                    ),
                    cmd,
                    [cut(m, 200) for m in list(pod_lines.values())[:3]],
                    affects=n,
                    namespaces=sorted({r.split("/")[0] for r in pod_lines}),
                    covers=set(pod_lines),
                ),
            )
        )
    return rollup(hits, "pods wait for", limit=3)
