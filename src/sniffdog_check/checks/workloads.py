"""Workloads whose containers keep dying, whatever their rollout says: a Deployment can be "available" and still lose a
container to its memory limit every few minutes."""

from __future__ import annotations

from collections import defaultdict

from ..times import ts
from .base import Finding, Snapshot, check, name, namespace, spec, status
from .rollouts import Ix, finished, plural, pod_ref, rollup, step_for

WITHIN = 3600.0  # a death longer ago than this is history
OFTEN = 3  # so many restarts of a container that runs again: more than an accident


def _quantity(limit) -> str:
    return f" (limit {limit})" if limit else ""


@check("workloads", needs=("pods", "replicasets"), rank=40)
def containers_keep_dying(snap: Snapshot):
    """Containers that restart again and again, or were killed for memory, in the last hour."""
    ix = Ix(snap)
    groups: dict[tuple[str, str, str, str], list] = defaultdict(list)
    for pod in snap.get("pods"):
        if finished(pod):
            continue
        kind, owner = ix.top_owner(pod)
        if kind in ("Job", "CronJob"):
            continue  # the jobs checks tell that story
        limits = {c.get("name"): ((c.get("resources") or {}).get("limits") or {}).get("memory") for c in spec(pod).get("containers") or []}
        for c in status(pod).get("containerStatuses") or []:
            state, last = c.get("state") or {}, (c.get("lastState") or {}).get("terminated") or {}
            dead = state.get("terminated") or last
            at, restarts = ts(dead.get("finishedAt")), c.get("restartCount") or 0
            looping = (state.get("waiting") or {}).get("reason") == "CrashLoopBackOff"
            memory = dead.get("reason") == "OOMKilled"
            if not dead or not (looping or (at is not None and at >= snap.now - WITHIN and restarts and (memory or restarts >= OFTEN))):
                continue
            why = "oom" if memory else "liveness" if ix.liveness_kills(pod) else "crash"
            groups[(namespace(pod), kind, owner, why)].append((pod, c, dead, limits.get(c.get("name")), looping, at))
    hits = []
    for (ns, kind, owner, why), rows in groups.items():
        siblings = [p for p in ix.pods_in[ns] if not finished(p) and ix.top_owner(p) == (kind, owner)]
        pod, c, dead, limit, _, _ = rows[0]
        restarts, looping = sum(r[1].get("restartCount") or 0 for r in rows), any(r[4] for r in rows)
        pods = {name(r[0]): r[0] for r in rows}
        s, be = ("s", "is") if len(pods) == 1 else ("", "are")
        what = {"oom": f"run{s} out of memory{_quantity(limit)} and {be} killed", "liveness": f"fail{s} the liveness probe and {be} restarted",
                "crash": f"exit{s} with code {dead.get('exitCode')} and {be} restarted"}[why]
        everybody = len({name(r[0]) for r in rows}) == len(siblings) > 1
        cause = ("Every replica does it, so it is likely how this workload is set up or built, not one bad pod." if everybody else
                 "Only some of its pods do it: compare them with the others, and look at the nodes they run on." if len(siblings) > 1 else
                 "There is one pod to look at, so nothing to compare it with.")
        step, command = step_for(why, ns, name(pod))
        hits.append((why, {"oom": "are killed for running out of memory", "liveness": "are restarted by their liveness probe",
                           "crash": "keep crashing"}[why],
                     Finding("containers_keep_dying", "workloads", "broken" if looping else "at_risk", f"{ns}/{kind.lower()}/{owner}",
                             f"{ns}/{owner}: {plural(len(pods), 'pod')} of {len(siblings) or len(pods)} {what}", cause, step, command,
                             [f"{name(r[0])}: container {r[1].get('name')}, last exit {r[2].get('reason') or 'Error'} ({r[2].get('exitCode')}), "
                              f"restarted {r[1].get('restartCount') or 0} times" for r in rows[:5]],
                             min((r[5] for r in rows if r[5]), default=None), affects=restarts, namespaces=[ns],
                             covers={pod_ref(p) for p in pods.values()})))
    yield from rollup(hits, "workloads")
