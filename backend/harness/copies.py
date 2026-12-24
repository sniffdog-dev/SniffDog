"""What a test copy needs to be let into a cluster, why one did not start, and when the copies may go.

A copy is the workload's own pods under another name. In a small cluster that is all there is to it. In a company's cluster other
things look at it too. Each of them is answered or told here, so that nobody has to guess behind "not ready within 300s":

* Rules that ask for an owner, a team or a cost centre read the labels of the Deployment itself. A copy goes without those of
  its original, because tools that deploy from Git find what is theirs by them. Where it is turned down, it is offered again with
  the labels that no such tool reads.
* Quotas, size limits and security levels are checked when a pod is made, not when its Deployment is. So one pod of each side is
  shown to the API server first, which checks it like any other and keeps nothing.
* A copy does not push other pods off their machine, however important its original is.
* An autoscaler counts the copies among the workload's own pods, and may take some of those away while the copies help out. The
  copies go when the workload can do without them.

Everything here decides from objects as the API has them; ``executors.py`` asks and writes.
"""

from __future__ import annotations

import copy
import logging
import math
import re
from dataclasses import dataclass

from .causal import CLONE_SAFE_KEY, TWO_ARM
from .checks.access import _pull_kind
from .checks.nodes import quantity
from .masking import error_words, mask_text

logger = logging.getLogger(__name__)

ARM_LABEL = "sniffdog.io/arm"
NOT_NOW = "not now"  # why a run was held: nothing is wrong with the fix, but this account may not test it, or a rule is in the way


class NoCopies(Exception):
    """The cluster refused the test copies when the test was to start: then nothing starts in their place."""


NEVER = ("the copy with the fix never started", "the copy with the fix never became ready")  # how such a verdict begins
TROUBLE_AFTER = 45.0  # seconds in which a copy that is not ready means nothing yet
HAND_BACK = 120.0  # seconds the last copy stays for a workload that has fewer pods than when the test began
WORDS = 300  # of what a cluster says, for a person

# ── what a copy wears ─────────────────────────────────────────────────

# by these, tools that deploy from Git, a chart or a dev loop find what is theirs, and delete or rewrite what they don't know
_TRACKING = ("argocd.argoproj.io/", "kustomize.toolkit.fluxcd.io/", "helm.toolkit.fluxcd.io/", "fluxcd.io/", "meta.helm.sh/",
             "helm.sh/", "kubectl.kubernetes.io/", "deployment.kubernetes.io/", "applyset.kubernetes.io/", "kapp.k14s.io/",
             "config.k8s.io/", "cli-utils.sigs.k8s.io/", "configsync.gke.io/", "configmanagement.gke.io/", "fleet.cattle.io/",
             "objectset.rio.cattle.io/", "operators.coreos.com/", "olm.", "skaffold.dev/", "tilt.dev/", "pulumi.com/", "keel.sh/",
             "sniffdog.io/")
_TRACKING_NAMES = frozenset({"app.kubernetes.io/instance", "app.kubernetes.io/managed-by", "chart", "heritage", "release"})


def clothes(original: dict) -> dict:
    """The labels and annotations of a Deployment that a company's rules may ask for."""
    meta = original.get("metadata") or {}

    def plain(found: dict | None) -> dict:
        return {k: v for k, v in (found or {}).items() if k not in _TRACKING_NAMES and not k.startswith(_TRACKING)}

    return {part: kept for part in ("labels", "annotations") if (kept := plain(meta.get(part)))}


def undressed(pod: dict) -> None:
    """Take the priority off a copy's pods. The API server gives a pod the right to push others out by its class alone, and a
    test must not cost anybody else a pod."""
    for name in ("priorityClassName", "priority", "preemptionPolicy"):
        pod.pop(name, None)


def dressed(body: dict, original: dict) -> dict | None:
    """The same copy with what its original wears, for a cluster that turned it down without; None when that changes nothing. Never
    its priority: a rule that asks for one is told, and no other pod is pushed out for a test."""
    out = copy.deepcopy(body)
    for part, more in clothes(original).items():
        out["metadata"][part] = {**more, **(out["metadata"].get(part) or {})}
    return out if out != body else None


def other_clothes(exc: BaseException, body: dict, original: dict) -> dict | None:
    """What to offer after a copy was turned down: the same with what its original wears, where a rule may have asked for that."""
    said = refused(exc)
    return dressed(body, original) if said and not for_want_of_room(said) else None


# ── what the cluster says about it ───────────────────────────────

_NO_RIGHT = re.compile(r'\bcannot \w+ resource "')
_CANT_SAY = ("does not support dry run", "failed calling webhook", "failed to call webhook", "error calling")
_WHAT = re.compile(r'^(?:\(\d+\)\s*)?(?:(?:Forbidden|Bad Request|Unprocessable Entity|Invalid)\s*:\s*)?'
                   r'(?:[\w./-]+ "[^"]*" is (?:forbidden|invalid): )?', re.I)
_HOOK = re.compile(r'(?:error when creating [^:]*: )?admission webhook "([^"]+)" denied the request:?\s*')
_POLICY = re.compile(r"ValidatingAdmissionPolicy '([^']+)' with binding '[^']+' denied request:\s*")
_ROOM = re.compile(r"exceeded quota|\bInsufficient \S|nodes? (?:are|is) available|Too many pods|didn't match pod (?:anti-)?affinity"
                   r"|topology spread", re.I)


def in_short(said: str) -> str:
    """What a cluster says, without the name of the object it says it about, and who says it at the end."""
    said = _WHAT.sub("", " ".join(str(said or "").split()), count=1)
    by = ""
    for pattern, kind in ((_HOOK, "says"), (_POLICY, "policy")):
        if m := pattern.search(said):
            said, by = said[:m.start()] + said[m.end():], f" ({kind} {m.group(1)})"
    said = mask_text(said).strip().rstrip(".")
    return (said if len(said) <= WORDS else said[:WORDS].rsplit(" ", 1)[0] + "…") + by


def no_right(said: str) -> bool:
    """Whether the cluster said no because this account lacks a right, and not because of what it was asked for."""
    return bool(_NO_RIGHT.search(said))


def refused(exc: BaseException) -> str:
    """The rule that turned something down, in the cluster's words; "" when it was something else: no right to ask, a server in
    trouble, a check that can't be asked without storing anything."""
    said = error_words(exc)
    if any(x in said for x in _CANT_SAY) or _NO_RIGHT.search(said):
        return ""
    if getattr(exc, "status", None) not in (400, 403, 422) and "denied the request" not in said:
        return ""
    return in_short(said)


def for_want_of_room(said: str) -> bool:
    """Whether that is about how much else runs there, and not about the pod itself."""
    return bool(_ROOM.search(said))


def pod_of(body: dict, owner: dict | None = None) -> dict:
    """The pod that a copy's controller will ask for. ``owner``: a ReplicaSet to name as its controller, because some clusters
    let no pod in that nobody owns."""
    template = copy.deepcopy(body["spec"]["template"])
    meta = {k: v for k, v in (template.get("metadata") or {}).items() if k in ("labels", "annotations") and v}
    meta["generateName"] = f"{body['metadata']['name'][:50].rstrip('-')}-"
    if owner and (found := owner.get("metadata") or {}).get("uid"):
        meta["ownerReferences"] = [{"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": found.get("name"),
                                    "uid": found["uid"], "controller": True}]
    return {"apiVersion": "v1", "kind": "Pod", "metadata": meta, "spec": template["spec"]}


@dataclass(frozen=True)
class LetIn:
    """What the API server says to the copies of a test before any of them is made."""

    ok: bool
    words: str = ""  # why not
    change: bool = False  # it is the change itself that is not allowed there, so production could not have it either
    replace: bool = True  # False: no new pod of the workload would be let in, so none that runs may be taken away
    room: bool = True  # False: there is only no room beside the pods that run, so some of those can be tested on instead
    pods: tuple = ()  # one pod of each side as the server would store it: with its defaults and what is put into every pod
    asked: bool = True  # False: this account may not ask, so nothing is known before the test starts


# ── room ────────────────────────────────────────────────────────────

_ONE_A_SIDE = ("count/deployments.apps", "count/replicasets.apps")
_SCOPED_IN = {"NotTerminating", "NotBestEffort"}  # quotas for these count the pods of a web service too


def _uses(pod: dict, kind: str, resource: str) -> float:
    """What a quota counts for a pod: its containers (and sidecars) added up, or its biggest init container."""
    def of(c: dict) -> float:
        given = c.get("resources") or {}
        value = (given.get(kind) or {}).get(resource)
        if value is None and kind == "requests":  # what is not asked for is asked for as much as is allowed
            value = (given.get("limits") or {}).get(resource)
        return quantity(value) or 0.0

    spec = pod.get("spec") or {}
    first = spec.get("initContainers") or []
    running = sum(map(of, spec.get("containers") or [])) + sum(of(c) for c in first if c.get("restartPolicy") == "Always")
    return max(running, max((of(c) for c in first if c.get("restartPolicy") != "Always"), default=0.0)) + (
        quantity((spec.get("overhead") or {}).get(resource)) or 0.0)


def _need(name: str, pods: list[dict]) -> float:
    """What one pod of each side takes from the entry ``name`` of a quota."""
    if name in ("pods", "count/pods"):
        return float(len(pods))
    kind, _, resource = name.partition(".")
    if kind not in ("requests", "limits"):
        kind, resource = "requests", name
        if name not in ("cpu", "memory", "ephemeral-storage"):
            return 0.0  # a count of something else
    return sum(_uses(p, kind, resource) for p in pods)


def _said(resource: str, value: float) -> str:
    if resource.endswith("cpu"):
        return f"{value * 1000:.0f}m" if value < 10 else f"{value:g}"
    if resource.endswith(("memory", "storage")):
        return f"{value / 2**30:.3g}Gi" if value >= 2**30 else f"{value / 2**20:.0f}Mi"
    return f"{value:g}"


def room(quotas: list[dict], pods: list[dict]) -> tuple[int | None, str]:
    """(how many copies of each side the quotas of the namespace leave room for, which one is the narrowest and why). None when
    no quota says anything about it. Room for one more pod of the workload itself (the last of ``pods`` is one) stays free: it may
    have to grow or to replace a pod while the copies are there."""
    least, why = None, ""
    for q in quotas:
        spec, status = q.get("spec") or {}, q.get("status") or {}
        scopes = set(spec.get("scopes") or []) | {s.get("scopeName") for s in (spec.get("scopeSelector") or {}).get(
            "matchExpressions") or []}
        if scopes - _SCOPED_IN:
            continue
        for name, hard in (status.get("hard") or spec.get("hard") or {}).items():
            need, most = _need(name, pods), quantity(hard)
            used = quantity((status.get("used") or {}).get(name)) or 0.0
            if name in _ONE_A_SIDE:  # however many copies a side has, it is one Deployment
                if most is None or most - used >= len(pods):
                    continue
                need = most + 1.0
            if not need or most is None:
                continue
            spare = 0.0 if name in _ONE_A_SIDE else _need(name, pods[-1:])
            fits = max(0, math.floor((most - used - spare) / need + 1e-9))
            if least is None or fits < least:
                left = max(0.0, most - used)
                takes = float(len(pods)) if name in _ONE_A_SIDE else need
                least, why = fits, (f"the quota {(q.get('metadata') or {}).get('name')} has {_said(name, left)} of {_said(name, most)} "
                                    f"{name} left, a copy with the change and one without take {_said(name, takes)}"
                                    + (f", and {_said(name, spare)} stays free for a pod of its own" if spare else ""))
    return least, why


# ── why a copy does not start ───────────────────────────────

@dataclass(frozen=True)
class Trouble:
    """Why the pods of a copy are not ready."""

    words: str
    own: bool  # it lies in what the pods run or how they are set up, not in how much room there is or in the moment
    stuck: bool = False  # nothing runs, and trying again has not helped so far
    final: bool = False  # waiting longer changes nothing


_NO_IMAGE = ("ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable")
_NOT_SET_UP = ("CreateContainerConfigError", "CreateContainerError", "RunContainerError")
_MOUNTS = ("FailedMount", "FailedAttachVolume", "FailedCreatePodSandBox")


def _condition(obj: dict, kind: str) -> dict:
    return next((c for c in (obj.get("status") or {}).get("conditions") or [] if c.get("type") == kind), {})


def _of_container(c: dict, first: bool, pulling: str = "") -> Trouble | None:
    """``pulling``: what an event says about getting its image."""
    name, state, last = c.get("name", "?"), c.get("state") or {}, ((c.get("lastState") or {}).get("terminated") or {})
    who, waiting = f"{'init container' if first else 'container'} {name}", state.get("waiting") or {}
    reason, message = waiting.get("reason") or "", in_short(waiting.get("message") or "")
    ended = state.get("terminated") or last
    how = "it was killed for using too much memory (OOMKilled)" if ended.get("reason") == "OOMKilled" else (
        f"it ended with exit code {ended['exitCode']}" if ended.get("exitCode") is not None else "")
    if reason == "CrashLoopBackOff" or (reason in ("", "Completed") and (c.get("restartCount") or 0) >= 2 and ended.get("exitCode")):
        return Trouble(f"CrashLoopBackOff: {who} keeps crashing{', ' + how if how else ''}", own=True, stuck=True)
    if reason in _NO_IMAGE:
        # an image that is not there is the change's fault. A registry that is slow, down, full or asks for a login is not: the
        # unchanged copy may start only because its image is on the node already
        said, final = pulling or message, reason in ("InvalidImageName", "ErrImageNeverPull")
        own = final or _pull_kind(f"{message} {pulling}") == "notfound"
        return Trouble(f"{reason}{f' ({said})' if said else ''}", own=own, stuck=True, final=final)
    if reason in _NOT_SET_UP:
        return Trouble(f"{reason}{f' ({message})' if message else ''}", own=True, stuck=True)
    if first and (state.get("terminated") or {}).get("exitCode"):
        return Trouble(f"{who} failed, {how}", own=True, stuck=True)
    return None


def _about(events: list[dict], pod: str, *reasons: str, says: str = "") -> str:
    """The latest thing said about a pod for one of these reasons."""
    said = [e for e in events if (e.get("involvedObject") or {}).get("name") == pod and e.get("reason") in reasons
            and says in (e.get("message") or "")]
    latest = max(said, key=lambda e: str(e.get("lastTimestamp") or e.get("eventTime") or ""), default={})
    return in_short(latest.get("message") or "")


def why_not_started(deployment: dict, pods: list[dict], events: list[dict]) -> Trouble | None:
    """What keeps the pods of one side from being ready, as far as Kubernetes says; None when it says nothing (yet)."""
    failure = _condition(deployment, "ReplicaFailure")
    waiting: list[Trouble] = []
    for pod in pods:
        if (pod.get("metadata") or {}).get("deletionTimestamp"):
            continue
        name, status = (pod.get("metadata") or {}).get("name", "?"), pod.get("status") or {}
        placed = _condition(pod, "PodScheduled")
        if placed.get("status") == "False":
            said = in_short(placed.get("message") or placed.get("reason") or "")
            waiting.append(Trouble(f"{'no room on the nodes' if for_want_of_room(said) else 'it has no node yet'}: {said}", own=False))
            continue
        pulling = _about(events, name, "Failed", says="pull image")
        for first, group in ((True, "initContainerStatuses"), (False, "containerStatuses")):
            for c in status.get(group) or []:
                if found := _of_container(c, first, pulling):
                    waiting.append(found)
        if stuck := _about(events, name, *_MOUNTS):
            if not any(c.get("state", {}).get("running") for c in status.get("containerStatuses") or []):
                waiting.append(Trouble(f"it can't be set up on its node: {stuck}", own=False))
        running = [c for c in status.get("containerStatuses") or [] if (c.get("state") or {}).get("running")]
        if running and not all(c.get("ready") for c in status.get("containerStatuses") or []):
            check = _about(events, name, "Unhealthy")
            waiting.append(Trouble(f"it runs, but does not become ready{': ' + check if check else ''}", own=True))
        elif running and (gate := next((c for c in status.get("conditions") or [] if c.get("status") == "False" and c.get(
                "type") not in ("Ready", "ContainersReady", "Initialized", "PodScheduled", "DisruptionTarget")), None)):
            waiting.append(Trouble(f"it runs, but is still waiting for {gate['type']}", own=False))
    if failure.get("status") == "True":
        said = in_short(failure.get("message") or failure.get("reason") or "")
        narrow = for_want_of_room(said)
        waiting.insert(0, Trouble(f"the cluster lets no pod of it in: {said}", own=not narrow, stuck=not narrow, final=not narrow))
    return next((t for t in waiting if t.own), waiting[0] if waiting else None)


# ── what a copy would do to what it shares ──────────────────

# a copy of the same version does what every restart of the workload does. A copy with another version may take a database further
# than the pods in production understand, and that stays when the copy is gone.
_MIGRATES = re.compile(
    r"(?<![a-z])(?:migrat(?:e|es|ion|ions|or)|flyway|liquibase|alembic|dbmate|sqitch|goose|db:(?:migrate|prepare|setup|push|deploy|"
    r"reset|seed)|upgrade\s+heads?|schema:(?:update|load|migrate)|ecto\.migrate|db\s+push|diesel\s+(?:migration|setup)|atlas\s+"
    r"(?:migrate|schema)\s+apply)(?![a-z])", re.I)
_SET_TO_MIGRATE = re.compile(r"MIGRAT|FLYWAY_?ENABLED|LIQUIBASE_?ENABLED", re.I)
_LEFT_OUT = re.compile(r"--?(?:no|skip|without)[-_]?\w*migrat\S*", re.I)
_YES = ("1", "true", "yes", "on", "always")


def changes_a_database(pod: dict) -> str:
    """The container that seems to change a database each time a pod starts, or "". What a program does by itself when it starts
    can't be seen from here."""
    for c in (pod.get("initContainers") or []) + (pod.get("containers") or []):
        line = _LEFT_OUT.sub(" ", " ".join(str(x) for x in (c.get("command") or []) + (c.get("args") or [])))
        if _MIGRATES.search(line) or (c in (pod.get("initContainers") or []) and _MIGRATES.search(c.get("name") or "")):
            return c.get("name") or "?"
        if any(_SET_TO_MIGRATE.search(e.get("name") or "") and str(e.get("value") or "").strip().lower() in _YES
               for e in c.get("env") or []):
            return c.get("name") or "?"
    return ""


def runs_something_else(before: dict, after: dict) -> bool:
    """Whether the pods would run another program or version of it: an image, or what is started in it."""
    def runs(pod: dict) -> dict:
        return {c.get("name"): (c.get("image"), c.get("command") or [], c.get("args") or [])
                for c in (pod.get("initContainers") or []) + (pod.get("containers") or [])}

    return runs(before) != runs(after)


def beside_production(before: dict, after: dict, vouched: bool) -> list[str]:
    """Why a copy with this change must not run next to production on the same databases."""
    if vouched or not runs_something_else(before, after) or not (who := changes_a_database(after)):
        return []
    return [f"its container {who} changes a database when a pod starts, and a copy with another version would do that to the one "
            f"production uses. Annotate {CLONE_SAFE_KEY}=true if both versions can live with that"]


# ── asking the cluster ─────────────────────────────────

class CopiesOnCluster:
    """The part of ``K8sDeploymentExecutor`` that asks the cluster about copies and lets them go."""

    async def _offer(self, namespace: str, body: dict, original: dict, **how):
        """Create a copy. Where the rules of the cluster turn it down, once more with what its original wears."""
        try:
            return await self._call(self._apps.create_namespaced_deployment, namespace, body, **how)
        except Exception as exc:
            other = other_clothes(exc, body, original)
            if other is None:
                raise
        return await self._call(self._apps.create_namespaced_deployment, namespace, other, **how)

    async def _controller_of(self, original: dict) -> dict | None:
        """A ReplicaSet of the workload, to name as the owner of a pod that is only shown to the server."""
        from .executors import _api_dict

        meta = original.get("metadata") or {}
        try:
            sets = _api_dict(await self._call(self._apps.list_namespaced_replica_set, meta.get("namespace"))).get("items") or []
        except Exception as exc:  # noqa: BLE001 - only clusters that let no pod in without an owner need it
            logger.info("cannot read the ReplicaSets of %s: %s", meta.get("name"), error_words(exc))
            return None
        return next((s for s in sets if any(o.get("uid") == meta.get("uid") for o in (s.get("metadata") or {}).get(
            "ownerReferences") or [])), None)

    async def let_in(self, contract, snapshots: dict, design: str, *, replicas: int = 1) -> LetIn:
        """What the API server says to the copies of this test, before any is made. Raises when it can't be asked."""
        from .executors import _api_dict

        plan = self._arm_plan(contract, design)
        ns = plan["namespace"]
        original = _api_dict(await self._call(self._apps.read_namespaced_deployment, plan["source"], ns))
        bodies = self._arm_bodies(contract, design, original, snapshots, replicas)
        if unsafe := await self._changed_copy_blockers(contract, original, bodies, ns):
            return LetIn(False, f"the changed copy is not safe to run: {'; '.join(unsafe)}")
        owner, pods, no, of_pods = await self._controller_of(original), [], {}, set()
        for body in bodies:
            side = body["metadata"]["labels"][ARM_LABEL]
            try:
                stored = _api_dict(await self._offer(ns, body, original, dry_run="All")) or body
            except Exception as exc:
                if not (said := refused(exc)):
                    raise
                no[side] = said
                continue
            pod = pod_of(stored, owner)
            try:
                pod = _api_dict(await self._call(self._core.create_namespaced_pod, ns, pod, dry_run="All")) or pod
            except Exception as exc:  # noqa: BLE001 - who may not make pods learns it when the test starts, as before
                if said := refused(exc):
                    no[side] = said
                    of_pods.add(side)
            pods.append(pod)
        if not no:
            return LetIn(True, pods=tuple(pods))
        said = no.get("treatment") or next(iter(no.values()))
        if for_want_of_room(said):
            return LetIn(False, f"there is no room for a copy: {said}", room=False, pods=tuple(pods))
        change = design == TWO_ARM and set(no) == {"treatment"}  # the unchanged one was let in
        if of_pods and not change:
            who = f"{ns}/{plan['source']}"
            return LetIn(False, f"a pod of {who} that stops now does not come back, because the cluster lets no new one in: {said}",
                         replace=False, pods=tuple(pods))
        return LetIn(False, said if change else f"the cluster lets no copy of it in: {said}", change=change, pods=tuple(pods))

    async def room_for_copies(self, contract, snapshots: dict, design: str) -> tuple[int | None, str]:
        """How many copies of each side the quotas of the namespace leave room for, and what is narrow. None: nothing limits it, or
        it can't be read."""
        from .executors import _api_dict

        plan = self._arm_plan(contract, design)
        try:
            quotas = _api_dict(await self._call(self._core.list_namespaced_resource_quota, plan["namespace"])).get("items") or []
            if not quotas:
                return None, ""
            original = _api_dict(await self._call(self._apps.read_namespaced_deployment, plan["source"], plan["namespace"]))
            return room(quotas, [pod_of(b) for b in self._arm_bodies(contract, design, original, snapshots, 1)])
        except Exception as exc:  # noqa: BLE001 - the copies that don't fit say so themselves
            logger.info("cannot tell how much room there is in %s: %s", plan["namespace"], error_words(exc))
            return None, ""

    async def _sides(self, arms: dict) -> dict[str, dict]:
        """{side: the copy's Deployment} of the sides that are copies."""
        from .executors import _api_dict

        return {side: _api_dict(await self._call(self._apps.read_namespaced_deployment, arms[side]["name"], arms["namespace"]))
                for side in ("treatment", "control") if not arms[side].get("existing")}

    async def arms_up(self, arms: dict) -> dict[str, int]:
        """{side: how many of its copies are ready}."""
        return {side: (dep.get("status") or {}).get("availableReplicas") or 0 for side, dep in (await self._sides(arms)).items()}

    async def arm_troubles(self, arms: dict) -> dict[str, Trouble | None]:
        """{side: why its copies are not ready}, as far as Kubernetes says."""
        from .executors import _api_dict

        if self._core is None:
            return {}
        out: dict[str, Trouble | None] = {}
        try:
            events = _api_dict(await self._call(self._core.list_namespaced_event, arms["namespace"])).get("items") or []
        except Exception as exc:  # noqa: BLE001 - they only say more than the pods do
            logger.info("cannot read the events of %s: %s", arms["namespace"], error_words(exc))
            events = []
        try:
            for side, dep in (await self._sides(arms)).items():
                out[side] = why_not_started(dep, await self._pods(arms["namespace"], dep), events)
        except Exception as exc:  # noqa: BLE001 - the verdict stands without it
            logger.info("could not read why the copies are not ready: %s", error_words(exc))
        return out

    async def short_of(self, arms: dict) -> int:
        """How many ready pods the workload itself has fewer than when the test began; 0 when that can't be read."""
        from .executors import _api_dict

        source = arms.get("source") or arms["control"]["name"]
        try:
            dep = _api_dict(await self._call(self._apps.read_namespaced_deployment, source, arms["namespace"]))
            return max(0, int(arms.get("stood") or 0) - int((dep.get("status") or {}).get("availableReplicas") or 0))
        except Exception as exc:  # noqa: BLE001 - then the copies go at once, as they always did
            logger.info("cannot read how many pods %s has: %s", source, error_words(exc))
            return 0

    async def thin_out(self, arms: dict) -> None:
        """Take the copies away except one that runs what production runs."""
        stays = "treatment" if arms["control"].get("existing") else "control"
        if stays == "control":
            await self._call(self._apps.delete_namespaced_deployment, arms["treatment"]["name"], arms["namespace"],
                             propagation_policy="Background")
        if (arms.get("replicas") or 1) > 1:
            await self._call(self._apps.patch_namespaced_deployment, arms[stays]["name"], arms["namespace"], {"spec": {"replicas": 1}})
