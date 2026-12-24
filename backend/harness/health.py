"""Is the workload healthy? Judged from what the Kubernetes API says, so crash loops, image faults and Services with
no endpoints can be fixed and checked without Prometheus.

"Healthy" means: the rollout is complete, every wanted pod is ready, nothing is waiting in a broken state, nothing
restarted since the change began, and the workload's Services have ready endpoints. It does not mean the service
answers correctly; where metrics exist they are read as well. What cannot be read is unknown, never healthy.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import asdict, dataclass, field

from .checks.network import _typo
from .undo import STUCK

SOAK_SECONDS = 60  # healthy this long, without a break, before anything is said about it
RESOLVE_TIMEOUT = 300  # how long after a confirmed change it may take to become healthy
ABORT_GRACE = 30  # a new broken state this long after the change undoes it
NO_POD_GRACE = 180  # no available pod for this long after the change undoes it
RECENT = 600  # before a change: a restart this recent counts as a problem today
ERROR_RATE_OK = 5.0  # percent: above this, a workload with ready pods is still failing its callers
MAX_WATCH = 3600  # restarts further apart than this cannot be watched for, so a quiet spell shows nothing
CRASH_BACKOFF = 300  # the longest the kubelet waits before it starts a crashing container again
EARLY_DEATH = 120  # a run this short is a failure a fresh copy will show too, within the time it is watched
DEATHS_ON_COPY = 3  # how often the unchanged copy must die and be restarted before its dying says anything
ARM_LABEL = "sniffdog.io/arm"


@dataclass
class Health:
    problems: list[str] = field(default_factory=list)
    restarts: dict[str, int] = field(default_factory=dict)  # "pod/container" -> restart count
    broken: list[str] = field(default_factory=list)  # the broken waiting reasons seen
    available: int = 0
    desired: int = 0
    restarting: list[str] = field(default_factory=list)  # "pod/container" whose restarts count as a problem
    dying: list[str] = field(default_factory=list)  # "pod/container" that has lately died, again, soon after starting
    interval: float = 0.0  # seconds between those restarts, estimated (0: nothing to estimate from)
    first_kill: int = 0  # seconds before a failing liveness check first restarts a container
    declares_ports: bool = False  # without one, where a Service sends a number cannot be checked
    kinds: list[str] = field(default_factory=list)  # restarts, pending, not ready, rollout, port, broken reasons
    restart_only: bool = False  # nothing is wrong but restarts
    dangling: list[str] = field(default_factory=list)  # Services meant for it that select none of its pods
    oom_killed: bool = False  # within the last day, a container's last run was ended by its memory limit

    def to_dict(self) -> dict:
        return asdict(self)

    def words(self, limit: int = 3) -> str:
        more = len(self.problems) - limit
        return "; ".join(self.problems[:limit]) + (f"; and {more} more" if more > 0 else "")


def _ago(stamp: str | None, now: float) -> float | None:
    if not stamp:
        return None
    try:
        return now - _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _between(start: str | None, end: str | None) -> float:
    a, b = _ago(start, 0), _ago(end, 0)
    return max(0.0, a - b) if a is not None and b is not None else 0.0


def _every(status: dict, reason: str | None, started: str | None, now: float) -> float:
    """Roughly how often a container restarts: how long its last run lasted, or its age over its restarts."""
    last = (status.get("lastState") or {}).get("terminated") or {}
    lived = _between(last.get("startedAt"), last.get("finishedAt"))
    if reason in STUCK:
        return lived + CRASH_BACKOFF  # the kubelet never leaves a crashing container longer than this
    age, count = _ago(started, now), status.get("restartCount") or 0
    return max(lived, age / count if age and count else 0.0)


def _died_early(status: dict, now: float) -> bool:
    """Whether the container's last run ended recently and had lasted only briefly."""
    last = ((status.get("lastState") or {}).get("terminated")
            or (status.get("state") or {}).get("terminated") or {})
    started, ended = _ago(last.get("startedAt"), now), _ago(last.get("finishedAt"), now)
    return started is not None and ended is not None and ended < RECENT and started - ended <= EARLY_DEATH


def _killed_for_memory(status: dict, now: float) -> bool:
    for state in (status.get("lastState"), status.get("state")):
        end = (state or {}).get("terminated") or {}
        ended = _ago(end.get("finishedAt"), now)
        if end.get("reason") == "OOMKilled" and ended is not None and ended < 24 * 3600:
            return True
    return False


def watch_seconds(before: dict | None, now: "Health | None") -> float | None:
    """How long a workload must stay healthy before that says anything: past the first moment its liveness check
    could act and, where restarts were the trouble, past the next one due. None: too long to watch."""
    need = SOAK_SECONDS
    kill = now.first_kill if now is not None else 0
    if kill >= SOAK_SECONDS:
        need = kill + SOAK_SECONDS
    if before and before.get("restarting"):
        often = before.get("interval", 0.0) * 1.5
        if often > MAX_WATCH:
            return None
        need = max(need, RECENT, often)
    return need


_SAME_FAILURE = {"ErrImagePull": "ImagePullBackOff", "RunContainerError": "CrashLoopBackOff"}


def copy_cannot_show(before: dict, *, restart: bool) -> str | None:
    """Why comparing the health of two copies can't prove this change, or None. Only a container that fails to start, or
    keeps dying soon after it starts, shows the same trouble in a fresh copy; pods that restart later, wait to be
    scheduled or are not ready may not."""
    if restart:
        return "a restart can't be shown to help by comparing the health of a copy"
    if not before.get("broken") and not before.get("dying"):
        return ("on Kubernetes health, a copy can only be compared where a container fails to start or keeps dying "
                "soon after it starts")
    return None


def dies_too_seldom(health: "Health | None") -> str:
    """Why counting restarts can't show whether a fix helps, or "". A copy starts fresh: what lives for longer than a few minutes doesn't
    die in a test of a few minutes either, with the change or without it."""
    if not any((getattr(health, "restarts", None) or {}).values()) or health.broken or health.dying:
        return ""
    minutes = round(health.interval / 60)
    often = f" (it restarts about every {minutes} minutes)" if 2 <= minutes < 120 else ""
    return f"a copy starts fresh and would most likely not restart during a test{often}, so counting restarts would show nothing"


def judged_by_deaths(before: dict) -> bool:
    """Whether the trouble is a container that keeps dying: read between two starts nothing is "waiting", and a fresh
    copy is healthy until its first death, so only its dying again and again says it fails the same way."""
    return bool(before.get("dying")) and {_SAME_FAILURE.get(r, r) for r in before.get("broken") or []} <= {
        "CrashLoopBackOff"}


def deaths(copy: "Health", before: dict, first: dict) -> int:
    """How often the containers that die in the workload have been restarted on this copy since ``first``."""
    names = {key.rsplit("/", 1)[-1] for key in before.get("dying") or []}
    return max((count - first.get(key, 0) for key, count in copy.restarts.items()
                if key.rsplit("/", 1)[-1] in names), default=0)


def fails_the_same_way(copy: "Health", before: dict) -> bool:
    """Whether a copy shows the kind of failure the workload had before."""
    had = {_SAME_FAILURE.get(r, r) for r in before.get("broken") or []}
    if had & {_SAME_FAILURE.get(r, r) for r in copy.broken}:
        return True
    return "CrashLoopBackOff" in had and bool(copy.restarting)  # between two starts it is not "waiting"


def meant_for(service: dict, deployment: dict) -> bool:
    """Whether a Service that does not select this workload's pods was still written for it: it carries its name, or
    its selector is this workload's labels with a slip in them."""
    name = (deployment.get("metadata") or {}).get("name") or ""
    called = (service.get("metadata") or {}).get("name") or ""
    selector = (service.get("spec") or {}).get("selector") or {}
    if not selector or (service.get("spec") or {}).get("type") == "ExternalName":
        return False
    if called in (name, f"{name}-svc", f"{name}-service", f"{name}-headless"):
        return True
    labels = (((deployment.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    return all(k in labels and (v == labels[k] or _typo(v, labels[k])) for k, v in selector.items())


def assess(deployment: dict, pods: list[dict], services: list[tuple[dict, int]], *, unselected: tuple = (),
           restarts_before: dict[str, int] | None = None, now: float) -> Health:
    """``pods``: those the Deployment selects. ``services``: (Service, its ready endpoints). ``unselected``: the same
    for Services meant for it that do not select it: not this change's to repair, but callers are refused all the
    same. ``restarts_before``: the counts when the change began; None when there is no change yet, and a recent restart
    counts instead."""
    meta, spec, status = (deployment.get("metadata") or {}, deployment.get("spec") or {},
                          deployment.get("status") or {})
    desired = 1 if spec.get("replicas") is None else spec["replicas"]
    out = Health(desired=desired, available=status.get("availableReplicas") or 0)
    kinds: set[str] = set()

    def problem(kind: str, text: str) -> None:
        kinds.add(kind)
        out.problems.append(text)

    if not desired:
        problem("rollout", "no replicas are wanted, so nothing runs")
    if (status.get("observedGeneration") or 0) < (meta.get("generation") or 0):
        problem("rollout", "the latest change has not been taken up yet")
    if (status.get("updatedReplicas") or 0) < desired:
        problem("rollout", f"only {status.get('updatedReplicas') or 0} of {desired} pods run the current version")
    elif (status.get("replicas") or 0) > desired:
        problem("rollout", "pods of the previous version are still running")
    if (status.get("readyReplicas") or 0) < desired:
        problem("not ready", f"{status.get('readyReplicas') or 0} of {desired} pods are ready")

    is_copy = ARM_LABEL in (((spec.get("template") or {}).get("metadata") or {}).get("labels") or {})
    for pod in pods:
        pm, ps = pod.get("metadata") or {}, pod.get("status") or {}
        if pm.get("deletionTimestamp") or (ARM_LABEL in (pm.get("labels") or {}) and not is_copy):
            continue  # leaving, or a test copy behind the same labels
        who = pm.get("name", "?")
        for cond in ps.get("conditions") or []:
            if cond.get("type") == "PodScheduled" and cond.get("reason") == "Unschedulable":
                problem("pending", f"pod {who} cannot be scheduled")
        for c in (ps.get("initContainerStatuses") or []) + (ps.get("containerStatuses") or []):
            name, count = c.get("name", "?"), c.get("restartCount") or 0
            key = f"{who}/{name}"
            out.restarts[key] = count
            reason = ((c.get("state") or {}).get("waiting") or {}).get("reason")
            if reason in STUCK:
                out.broken.append(reason)
                problem(reason, f"container {name} of pod {who} is in {reason}")
            restarted = False
            if restarts_before is not None:
                if count > restarts_before.get(key, 0):
                    restarted = True
                    problem("restarts", f"container {name} of pod {who} restarted since the change")
            else:
                finished = _ago(((c.get("lastState") or {}).get("terminated") or {}).get("finishedAt"), now)
                if count and finished is not None and finished < RECENT:
                    restarted = True
                    problem("restarts", f"container {name} of pod {who} restarted recently ({count} times)")
            if restarted or (count and reason == "CrashLoopBackOff"):
                kinds.add("restarts")
                out.restarting.append(key)
                out.interval = max(out.interval, _every(c, reason, ps.get("startTime"), now))
            if count >= 2 and _died_early(c, now):
                out.dying.append(key)
            out.oom_killed = out.oom_killed or _killed_for_memory(c, now)

    containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []
    declared = [p for c in containers for p in c.get("ports") or []]
    names = {p.get("name") for p in declared}
    numbers = {p.get("containerPort") for p in declared}
    out.declares_ports = bool(declared)
    out.first_kill = max((_first_kill(c["livenessProbe"]) for c in containers if c.get("livenessProbe")), default=0)
    for svc, ready in services:
        name = (svc.get("metadata") or {}).get("name", "?")
        if not ready:
            problem("not ready", f"service {name} has no ready endpoints")
        for port in (svc.get("spec") or {}).get("ports") or []:
            target = port.get("targetPort")
            target = port.get("port") if target is None else target
            if isinstance(target, str) and not target.isdigit():
                if target not in names:
                    problem("port", f"service {name} sends to a port named '{target}' that no container declares")
            elif target is not None and numbers and int(target) not in numbers:
                problem("port", f"service {name} sends to port {target}, which no container declares")
    out.dangling = [f"service {(svc.get('metadata') or {}).get('name')} selects no pods of this workload and has no "
                    "ready endpoints" for svc, ready in unselected if not ready]
    out.broken = sorted(set(out.broken))
    out.kinds = sorted(kinds)
    out.restart_only = "restarts" in kinds and kinds <= {"restarts", "not ready"}
    return out


# ── changes that would make a workload look healthy without fixing it ─────────

_IDLE = re.compile(r"(^|[\s;&|/])(sleep|pause)(\s+(inf|infinity|\d+[smhd]?))?($|[\s;&|])|tail\s+-f|while\s+(true|:|\[)")
_ALWAYS_PASSES = re.compile(r"^\s*((/usr)?(/bin/)?(true|echo)\b|((/bin/)?(ba)?sh\s+-c\s+)?['\"]?(true|:|exit 0|echo)\b)")


LIVENESS_LIMIT = 300  # a liveness check that first acts later than this has in effect been switched off


def _first_kill(probe: dict) -> int:
    """Seconds before a failing liveness probe restarts its container (Kubernetes' defaults where unset)."""
    return (probe.get("initialDelaySeconds") or 0) + (probe.get("periodSeconds") or 10) * (
        probe.get("failureThreshold") or 3)


def _probes(container: dict) -> dict:
    return {k: container.get(k) for k in ("readinessProbe", "livenessProbe", "startupProbe") if container.get(k)}


def switches_off(before: dict, after: dict) -> str | None:
    """Why going from pod spec ``before`` to ``after`` would silence Kubernetes rather than fix anything, or None."""
    old = {c.get("name"): c for c in before.get("containers") or []}
    for c in after.get("containers") or []:
        was = old.get(c.get("name")) or {}
        gone = set(_probes(was)) - set(_probes(c))
        if gone:
            return f"it removes the {sorted(gone)[0].removesuffix('Probe')} check of container {c.get('name')}"
        for kind, probe in _probes(c).items():
            if kind == "livenessProbe" and was.get(kind) and _first_kill(probe) > max(LIVENESS_LIMIT,
                                                                                    _first_kill(was[kind])):
                return f"the liveness check of container {c.get('name')} would act only after {_first_kill(probe)}s"
            command = (probe.get("exec") or {}).get("command")
            if probe != was.get(kind) and command and _ALWAYS_PASSES.match(" ".join(command)):
                return f"the new {kind.removesuffix('Probe')} check of container {c.get('name')} always passes"
        if (c.get("command"), c.get("args")) != (was.get("command"), was.get("args")):
            line = " ".join([*(c.get("command") or []), *(c.get("args") or [])])
            if _IDLE.search(line) or _ALWAYS_PASSES.match(line):
                return f"container {c.get('name')} would only wait instead of running its program"
    return None
