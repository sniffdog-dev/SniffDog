"""The kinds of workload a fix can be for, and how each is named, read and written.

A Deployment goes by its plain name, as it always has ("checkout"). The others carry their kind: "statefulset/db",
"daemonset/agent". That one text is the workload's name wherever there is room for one name only: in the fix memory, a
submission, an entity or a receipt. A Sniffdog from before these kinds finds no Deployment called that, and changes
nothing.

What the rest of the harness asks of a workload (how many pods, how many are ready, is the rollout over) is answered in a
Deployment's words by ``like_deployment``, so nothing else has to know that a DaemonSet counts nodes.
"""

from __future__ import annotations

import copy
import datetime as _dt
import re
import time

DEPLOYMENT, STATEFULSET, DAEMONSET = "deployment", "statefulset", "daemonset"
KINDS = {DEPLOYMENT: "Deployment", STATEFULSET: "StatefulSet", DAEMONSET: "DaemonSet"}
_WORDS = {"deploy": DEPLOYMENT, "deployments": DEPLOYMENT, "sts": STATEFULSET, "statefulsets": STATEFULSET,
          "ds": DAEMONSET, "daemonsets": DAEMONSET, **{k: k for k in KINDS}}
READ = {DEPLOYMENT: "read_namespaced_deployment", STATEFULSET: "read_namespaced_stateful_set",
        DAEMONSET: "read_namespaced_daemon_set"}
PATCH = {DEPLOYMENT: "patch_namespaced_deployment", STATEFULSET: "patch_namespaced_stateful_set",
         DAEMONSET: "patch_namespaced_daemon_set"}
LIST = {DEPLOYMENT: "list_namespaced_deployment", STATEFULSET: "list_namespaced_stateful_set",
        DAEMONSET: "list_namespaced_daemon_set"}
SCALE = {DEPLOYMENT: "patch_namespaced_deployment_scale", STATEFULSET: "patch_namespaced_stateful_set_scale"}
# the label that says which version of the workload a pod runs
REVISION_LABEL = {DEPLOYMENT: "pod-template-hash", STATEFULSET: "controller-revision-hash",
                  DAEMONSET: "controller-revision-hash"}
# the five characters at the end of a name that Kubernetes makes up, and how much of a longer name it keeps before them
_RANDOM, _KEPT = "[bcdfghjklmnpqrstvwxz2456789]{5}", 58
_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")


def kind_of(word: str | None) -> str | None:
    """The kind a word means ("StatefulSet", "sts", "statefulsets.apps"), or None when it is none of these."""
    return _WORDS.get(str(word or "").strip().lower().split(".", 1)[0])


def split(target: str) -> tuple[str, str]:
    """(kind, name) of a workload as it is written down."""
    head, slash, name = str(target or "").partition("/")
    if not slash:
        return DEPLOYMENT, head
    if head not in KINDS:
        raise ValueError(f"'{target}' is not a workload: write a Deployment's name, statefulset/<name> or daemonset/<name>")
    return head, name


def target(kind: str, name: str) -> str:
    """The one text a workload goes by."""
    return name if kind == DEPLOYMENT else f"{kind}/{name}"


def is_target(text) -> bool:
    """Whether ``text`` is a workload's name as it is written down."""
    head, slash, name = str(text or "").partition("/")
    return bool(_NAME.fullmatch(name if slash else head)) and (not slash or head in KINDS)


def noun(target_: str) -> str:
    """What a person calls it: "deployment", "StatefulSet", "DaemonSet"."""
    kind = split(target_)[0]
    return "deployment" if kind == DEPLOYMENT else KINDS[kind]


def plain(target_: str) -> str:
    return split(target_)[1]


def where(namespace: str, target_: str) -> str:
    """The workload as a person reads it: "shop/checkout", "StatefulSet shop/db"."""
    kind, name = split(target_)
    return f"{namespace}/{name}" if kind == DEPLOYMENT else f"{KINDS[kind]} {namespace}/{name}"


def pod_names(target_: str, version: str = "") -> str:
    """A pattern for the names of this workload's pods as Kubernetes makes them, and of no other workload's: "app" is not "app-abc",
    nor the CronJob that is called "app" too. (Only of two names that are alike for 58 characters, Kubernetes makes pods that nobody
    can tell apart.) With ``version``, a Deployment's pod-template-hash, only the pods that run that."""
    kind, name = split(target_)
    room = _KEPT - len(name) - 1  # for the hash, and the dash after it
    if kind == STATEFULSET:
        out = f"{name}-(0|[1-9][0-9]{{0,3}})"
    elif kind == DAEMONSET or room < 1:
        out = f"{name}-"[:_KEPT] + _RANDOM
    elif version:
        out = f"{name}-{version}-"[:_KEPT] + _RANDOM
    else:  # the hash is a number below 2^32, spelled with these ten characters
        out = f"{name}-[456789bcdf]" + (f"{{6,10}}-{_RANDOM}" if room > 10 else f"{{1,{room}}}-?{_RANDOM}")
    return out.replace(".", "[.]")


_RELEASED, _MADE_UP = re.compile(f"(.+)-[456789bcdf]{{6,10}}-{_RANDOM}"), re.compile(f"(.+)-{_RANDOM}")


def by_pod_name(pod: str) -> tuple[str, str]:
    """(the workload this pod was of, a pattern for the names of its pods), going by nothing but its name: for pods that are gone.
    "api-7d9f8c6b5-x2x9q" is of the Deployment api; "api-agent-x7k2p" and "api-migrate-28xk4" are of a DaemonSet or a Job with a name of
    their own; "api-redis-0" stays what it is."""
    if found := _RELEASED.fullmatch(pod):
        return found[1], pod_names(found[1])
    if found := _MADE_UP.fullmatch(pod):
        return found[1], pod_names(f"{DAEMONSET}/{found[1]}")
    return pod, pod.replace(".", "[.]")


def selector_text(obj: dict) -> str:
    """The label selector of a workload's pods, as the API takes it; "" when it has none that can be written so."""
    labels = ((obj.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    return ",".join(f"{k}={v}" for k, v in labels.items())


def owner(obj: dict) -> dict | None:
    """What manages this object, when something does (an operator's own resource, usually)."""
    return next((o for o in (obj.get("metadata") or {}).get("ownerReferences") or [] if o.get("controller")), None)


def first_ordinal(obj: dict) -> int:
    return int(((obj.get("spec") or {}).get("ordinals") or {}).get("start") or 0)


def partition(obj: dict) -> int:
    """How many of a StatefulSet's pods, from its first one on, keep the version they have when it is changed."""
    rolling = ((obj.get("spec") or {}).get("updateStrategy") or {}).get("rollingUpdate") or {}
    return int(rolling.get("partition") or 0)


def replaced_by_hand(obj: dict) -> bool:
    """Whether its pods only take a change when somebody deletes them."""
    return ((obj.get("spec") or {}).get("updateStrategy") or {}).get("type") == "OnDelete"


def like_deployment(kind: str, obj: dict) -> dict:
    """The workload with its counts where a Deployment has them. For reading only: it is never sent back."""
    if kind == DEPLOYMENT:
        return obj
    out = copy.deepcopy(obj)
    spec, status = out.setdefault("spec", {}), out.get("status") or {}
    if kind == DAEMONSET:
        wanted = status.get("desiredNumberScheduled") or 0
        spec["replicas"] = wanted
        out["status"] = {"observedGeneration": status.get("observedGeneration"),
                         "replicas": status.get("currentNumberScheduled") or 0,
                         "updatedReplicas": status.get("updatedNumberScheduled") or 0,
                         "readyReplicas": status.get("numberReady") or 0,
                         "availableReplicas": status.get("numberAvailable") or 0}
    else:
        wanted = 1 if spec.get("replicas") is None else spec["replicas"]
        # the pods that are told to keep their version are where they should be: that is no rollout
        out["status"] = {**status, "updatedReplicas": min((status.get("updatedReplicas") or 0) + partition(obj), wanted)}
    if replaced_by_hand(obj):
        out["status"]["updatedReplicas"] = wanted
    return out


def starts_within(obj: dict) -> float:
    """How many seconds one of its pods may take to stop and to be up again, by its owner's own word: the grace period, and what
    its probes allow. At most half an hour."""
    pod = (((obj.get("spec") or {}).get("template") or {}).get("spec")) or {}
    up = 0.0
    for c in pod.get("containers") or []:
        probe, ready = c.get("startupProbe") or {}, c.get("readinessProbe") or {}
        up = max(up, float(ready.get("initialDelaySeconds") or 0), float(probe.get("initialDelaySeconds") or 0) + (
            float(probe.get("failureThreshold") or 3) * float(probe.get("periodSeconds") or 10)) if probe else 0.0)
    return min(float(pod.get("terminationGracePeriodSeconds") or 30) + up, 1800.0)


def all_at_once(obj: dict) -> bool:
    """Whether two versions of it never run side by side. Deployments have always had this, StatefulSets since Kubernetes 1.38."""
    spec = obj.get("spec") or {}
    return ((spec.get("strategy") or spec.get("updateStrategy") or {}).get("type")) == "Recreate"


UNREADY_SECONDS = 60.0  # a pod may lose its readiness for a moment; after this long it is taken for broken


def in_the_way(sts: dict, pods: list[dict], patience: float = UNREADY_SECONDS, now: float | None = None) -> list[str]:
    """The pods that keep a StatefulSet from taking a change, lowest first: to be deleted one at a time.

    A StatefulSet that replaces its pods in order waits until all of them are ready before it replaces one. A pod that is
    broken because of the old version is waited for forever, even once the template is right again: only deleting it lets the
    set go on. These are the pods that run another version than they should and are broken, or have not been ready for
    ``patience`` seconds (0 where it is their version that has just been taken back). The set would replace them in any case.
    None while another pod is on its way out, or is not ready though it runs what it should: never two at once."""
    from .parts import trouble

    status = sts.get("status") or {}
    wanted = status.get("updateRevision")
    if replaced_by_hand(sts) or all_at_once(sts) or not wanted or (sts.get("spec") or {}).get("podManagementPolicy") == "Parallel":
        return []
    if (status.get("observedGeneration") or 0) < ((sts.get("metadata") or {}).get("generation") or 0):
        return []  # it has not looked at the latest change yet: a pod deleted now would come back as it was
    first, now, out = first_ordinal(sts) + partition(sts), time.time() if now is None else now, []
    for pod in pods:
        meta = pod.get("metadata") or {}
        if meta.get("deletionTimestamp"):
            return []
        number = ordinal(meta.get("name") or "")
        if number is None or is_ready(pod):
            continue
        if number < first or (meta.get("labels") or {}).get(REVISION_LABEL[STATEFULSET]) == wanted:
            return []  # the set waits for this one, and rightly
        if trouble(pod) or now - unready_since(pod) >= patience:
            out.append((number, meta["name"]))
    return [name for _, name in sorted(out)]


def unready_since(pod: dict) -> float:
    """Since when a pod has not been ready, or for one that is ready: since when it has; 0 when nothing says so."""
    for c in (pod.get("status") or {}).get("conditions") or []:
        if c.get("type") == "Ready" and c.get("lastTransitionTime"):
            return _dt.datetime.fromisoformat(str(c["lastTransitionTime"]).replace("Z", "+00:00")).timestamp()
    return 0.0


def ordinal(pod: str) -> int | None:
    tail = pod.rpartition("-")[2]
    return int(tail) if tail.isdigit() else None


def is_ready(pod: dict) -> bool:
    """Ready, and not on its way out."""
    if (pod.get("metadata") or {}).get("deletionTimestamp"):
        return False
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in (pod.get("status") or {}).get("conditions") or [])
