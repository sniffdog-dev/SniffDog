"""Was it my deploy? An alibi, or a case, from what the metrics already recorded.

Two kinds of evidence, both already lying in Prometheus and neither needing a new test:

* **Time.** A cause comes before its effect. If errors were already up before the rollout began, the rollout did not
  start them. That is an alibi, and the only finding here that clears a deploy.
* **The rollout as an experiment.** While a Deployment rolls, old and new pods serve the same traffic side by side: a
  small natural experiment nobody had to plan. New pods failing while the old ones are fine is strong evidence against
  the new version. Both failing alike points away from it, but is *not* an alibi: a new version that exhausts a shared
  database hurts the old pods too. The answer says so every time.

Everything uncertain is said as uncertain: a rise that starts within the metric's own two-minute window of the rollout
is "together", never before or after.
"""

from __future__ import annotations

import math
import re
import statistics
import time
from dataclasses import dataclass

RATE_WINDOW = 120.0  # the named metrics are rates over two minutes: a rise seen at t began within the window before t
OVERLAP_SECONDS = 1800.0  # how long after its start a rollout's side-by-side phase is looked for
SUSPECT_SECONDS = 3600.0
CANDIDATES = ("error_rate", "p99_latency", "restart_count", "readiness_failures")
FLOOR = {"error_rate": 1.0, "p99_latency": 20.0, "restart_count": 0.5, "readiness_failures": 0.5, "memory_usage": 5.0,
         "cpu_throttled_pct": 5.0}  # a smaller rise is not "worse", whatever its ratio
UNIT = {"error_rate": "%", "p99_latency": " ms", "memory_usage": "%", "cpu_throttled_pct": "%"}
LIMITS = ["A rollback to an earlier version reuses its old ReplicaSet, so it does not show up here as a rollout.",
          "Only rollouts and what Sniffdog recorded are known: a config change, a feature flag or a change outside the "
          "cluster is not seen."]


@dataclass
class Onset:
    surely: float  # it was already worse at this time
    earliest: float  # it cannot have begun before this
    before: float  # the level before
    after: float  # and after


SIZE = 8  # readings a level must hold to count as one (4 minutes at the usual step)
STRONG = 5.0  # standard errors between two levels, after correcting for drift, before a shift is believed


def _episode(values: list[float]) -> tuple[int, int] | None:
    """The stretch [i, j) of readings that stands out most above all the others, if it clearly does: a spike that came
    and went, or a rise that lasts to the end.

    Neighbouring readings of a metric resemble each other, so n of them carry less than n readings' worth of evidence: the
    count is corrected by their correlation, measured around the two levels. Without that, ordinary drift looks like an
    incident."""
    import numpy as np

    v = np.asarray(values, dtype=float)
    n = len(v)
    if n < 2 * SIZE:
        return None
    sums = np.concatenate([[0.0], np.cumsum(v)])
    total, best = sums[-1], (0.0, 0, 0)
    for i in range(0, n - SIZE + 1):
        j = np.arange(i + SIZE, n + 1)
        inside = j - i
        outside = n - inside
        ok = outside >= SIZE
        if not ok.any():
            continue
        j, inside, outside = j[ok], inside[ok], outside[ok]
        part = sums[j] - sums[i]
        gap = part / inside - (total - part) / outside
        score = np.where(gap > 0, gap * gap * inside * outside / n, 0.0)  # how much of the movement it explains
        k = int(score.argmax())
        if score[k] > best[0]:
            best = (float(score[k]), i, int(j[k]))
    _, i, j = best
    if j == 0:
        return None
    inside = np.zeros(n, dtype=bool)
    inside[i:j] = True
    high, low = v[inside].mean(), v[~inside].mean()
    rest = v - np.where(inside, high, low)
    var = max(float((rest ** 2).sum()) / max(1, n - 3), float(np.ptp(v)) ** 2 * 1e-4, 1e-18)
    rho = min(0.98, max(0.0, float((rest[:-1] * rest[1:]).sum()) / max(1e-18, float((rest ** 2).sum()))))
    worth = (1 - rho) / (1 + rho)
    error = math.sqrt(var * (1 / max(1.0, inside.sum() * worth) + 1 / max(1.0, (~inside).sum() * worth)))
    return (i, j) if (high - low) / error >= STRONG else None


def onset(times: list[float], values: list[float | None], floor: float = 0.0, step: float = 30.0) -> Onset | None:
    """When a series went from its normal level to a clearly worse one, or None when it never did.

    Clearly worse: a level held for minutes, at least half as much again as normal and by at least ``floor``, that the
    readings before it hardly ever touched. ``surely`` is when it had covered half the way up, so "already worse by then"
    holds; ``earliest`` is the foot of the climb less the metric's own window, so "not before" holds."""
    pts = [(t, v) for t, v in zip(times, values) if v is not None and v == v]
    ts, vs = [p[0] for p in pts], [p[1] for p in pts]
    found, until = None, len(vs)
    for _ in range(6):  # several bursts: the first one is when it started
        here = _first_rise(ts[:until], vs[:until], floor, found.after if found else None)
        if here is None:
            break
        found, until = here
    return found


def _first_rise(ts: list[float], vs: list[float], floor: float, like: float | None) -> tuple[Onset, int] | None:
    span = _episode(vs)
    if span is None:
        return None
    start, top = span[0], statistics.median(vs[span[0]:span[1]])
    calm = vs[:start]
    if len(calm) < SIZE:
        return None  # it was already like this when the window opened: its start is not in view
    normal = statistics.median(calm)
    if top < max(normal * 1.5, normal + floor) or (like is not None and top < normal + 0.5 * (like - normal)):
        return None
    if like is None and sum(v >= top for v in calm) > 0.1 * len(calm):
        return None  # it has been this high before without anyone calling it trouble
    rise = top - normal

    def reaches(share: float, at: int) -> int | None:
        return next((i for i in range(at, len(vs) - 2) if min(vs[i:i + 3]) >= normal + share * rise), None)

    up = reaches(0.5, max(0, start - SIZE))
    if up is None or up + 1 < SIZE:
        return None
    spread = statistics.median(abs(v - normal) for v in calm) * 1.4826
    quiet = normal + max(2 * spread, 0.1 * rise)
    foot = up
    while foot > 0 and statistics.fmean(vs[max(0, foot - 2):foot + 1]) > quiet:
        foot -= 1
    # a slow climb starts inside the noise: draw its line back from half and three quarters of the way up to normal
    later = reaches(0.75, up)
    drawn = ts[up] - 2 * (ts[later] - ts[up]) if later is not None else ts[foot]
    return Onset(surely=ts[up], earliest=min(ts[foot], drawn) - RATE_WINDOW, before=normal, after=top), max(0, start - SIZE // 2)


def side_by_side(old: list[float | None], new: list[float | None], floor: float) -> dict | None:
    """Old and new pods over the readings where both served: their levels, and which way that points."""
    both = [(o, n) for o, n in zip(old, new) if o is not None and n is not None]
    if len(both) < 4:
        return None
    o, n = statistics.median(p[0] for p in both), statistics.median(p[1] for p in both)
    worse_share = sum(1 for a, b in both if b > a) / len(both)
    if n >= max(o * 1.5, o + floor) and worse_share >= 0.8:
        points = "new version is worse"
    elif o >= max(n * 1.5, n + floor) and worse_share <= 0.2:
        points = "new version is better"
    else:
        points = "both the same"
    return {"old": round(o, 3), "new": round(n, 3), "readings": len(both), "points_to": points}


def _clock(t: float) -> str:
    return time.strftime("%H:%M", time.localtime(t))


def _mins(seconds: float) -> str:
    m = int(round(abs(seconds) / 60))
    return "under a minute" if m < 1 else f"{m} min" if m < 120 else f"{m / 60:.1f} hours"


def judge(rollout: dict | None, start: Onset | None, compared: dict | None, *, metric: str, symptom: str, mine: str,
          window: str) -> dict:
    """The finding in one sentence with its evidence. verdict: alibi | suspect | points_away | cant_tell | nothing_wrong."""
    what, unit = metric.replace("_", " "), UNIT.get(metric, "")
    if start is None:
        return {"verdict": "nothing_wrong", "sentence": f"No clear rise in {what} on {symptom} in the last {window}, so there "
                "is nothing to blame anyone for.", "evidence": []}
    rose = f"{what} on {symptom} rose from {start.before:.3g}{unit} to {start.after:.3g}{unit}"
    evidence = [f"{rose}; it was already up at {_clock(start.surely)}"]
    if rollout is None:
        return {"verdict": "alibi", "sentence": f"Not yours: {mine} was not rolled out in the last {window}. {rose[0].upper()}"
                f"{rose[1:]} around {_clock(start.surely)}.", "evidence": evidence}
    at = rollout["at"]
    evidence.append(f"the rollout of {mine} began at {_clock(at)}: {'; '.join(rollout['words'])}")
    if compared:
        evidence.append(f"side by side during the rollout ({compared['readings']} readings): old pods {compared['old']:g}{unit}, "
                        f"new pods {compared['new']:g}{unit}: {compared['points_to']}")
    if start.surely < at - 30:
        worse = (" It may still have made things worse: the new pods did worse than the old ones during the rollout."
                 if compared and compared["points_to"] == "new version is worse" else "")
        return {"verdict": "alibi", "sentence": f"You have an alibi: {what} was already up {_mins(at - start.surely)} before your "
                f"rollout began. Your deploy did not start this.{worse}", "evidence": evidence}
    if compared and compared["points_to"] == "new version is worse":
        return {"verdict": "suspect", "sentence": f"It looks like your deploy: on the same traffic, the new pods had "
                f"{compared['new']:g}{unit} {what} and the old ones {compared['old']:g}{unit}.", "evidence": evidence}
    if start.earliest <= at:
        return {"verdict": "cant_tell", "sentence": f"They came together: {what} rose within a couple of minutes of your rollout, "
                "too close to say which came first.", "evidence": evidence}
    gap = _mins(start.surely - at)
    if compared:
        return {"verdict": "points_away", "sentence": f"It points away from your version, without clearing it: {what} rose {gap} "
                "after your rollout, but old and new pods did equally badly side by side. Something they share, such as a "
                "database, is the likelier place. If your version overloads that shared thing, it would look the same.",
                "evidence": evidence}
    return {"verdict": "suspect", "sentence": f"Your deploy is a suspect on timing alone: {what} rose {gap} after it began, and old "
            "and new pods never ran side by side long enough to compare.", "evidence": evidence}


# ── reading it from the cluster ──────────────────────────────────────────────

def rollouts(replicasets: list[dict], since: float) -> list[dict]:
    """Every rollout that began in the window: the Deployment, when, its pod hash, the one before, what changed."""
    from backend.harness.casualties import ts
    from backend.harness.undo import describe_template
    from backend.harness.workload import copy_name, is_copy

    by: dict[tuple[str, str], list] = {}
    for rs in replicasets:
        if is_copy(rs):  # a test's own copies come and go: that is no rollout
            continue
        meta = rs.get("metadata") or {}
        owner = next((r.get("name") for r in meta.get("ownerReferences") or [] if r.get("kind") == "Deployment"), None)
        made = ts(meta.get("creationTimestamp"))
        if owner and made and not copy_name(owner):
            by.setdefault((meta.get("namespace", ""), owner), []).append((made, rs))
    out = []
    for (ns, name), all_ in by.items():
        all_.sort(key=lambda p: p[0])
        for i, (made, rs) in enumerate(all_):
            if made < since:
                continue
            prev = all_[i - 1][1] if i else None  # None: the Deployment is new, or its older versions are no longer kept

            def template(r):
                return (r.get("spec") or {}).get("template") or {}

            out.append({"namespace": ns, "deployment": name, "at": made,
                        "hash": str((rs.get("metadata") or {}).get("name", "")).removeprefix(name + "-"),
                        "previous_hash": str((prev.get("metadata") or {}).get("name", "")).removeprefix(name + "-") if prev
                        else "", "words": describe_template(template(prev), template(rs)) if prev else ["the oldest version still on record"]})
    return sorted(out, key=lambda r: r["at"])


def _series(metrics, entity: str, metric: str, start: float, end: float, step: float,
            pods: tuple[str, str] | None = None) -> list[float | None]:
    """A named metric over time; with ``pods`` (deployment, pod hash) only that version's pods. An error rate with
    requests and no errors at all has no series in Prometheus: that is zero, not missing."""
    from backend.harness.kinds import pod_names

    def q(name: str) -> list[float | None]:
        text = metrics.query_for(entity, name)
        if text is None:
            return []
        if pods:
            text = text.replace(pod_names(pods[0]), pod_names(*pods))
        return metrics.range(text, start, end, step)

    got = q(metric)
    if metric == "error_rate":
        traffic = q("requests_per_second")
        if traffic:
            got = got or [None] * len(traffic)
            got = [0.0 if v is None and t is not None and t > 0 else v for v, t in zip(got, traffic)]
    return got


_NAMED = re.compile(r"\b(?:deployment|statefulset|daemonset|service|workload)\s+([a-z0-9][a-z0-9.-]*)/([a-z0-9][a-z0-9.-]*)", re.I)


def suffering(symptom: str, namespace: str, deployment: str) -> tuple[str, str]:
    """The workload ``symptom`` names: "namespace/name", a name, or a sentence that names one (a finding's title)."""
    symptom = symptom.strip()
    if " " in symptom:
        named = _NAMED.search(symptom)
        return (named.group(1), named.group(2)) if named else (namespace, deployment)
    ns, _, name = symptom.rpartition("/")
    return ns or namespace, name or deployment


def was_it_me(namespace: str, deployment: str, symptom: str = "", metric: str = "", hours: float = 6) -> dict:
    """Did this Deployment's last rollout start what is wrong with ``symptom`` (itself when left out)?"""
    from backend.harness.prometheus import k8s_entity_id

    from . import kit
    from .brief_cli import _items

    k, now = kit.kube(quiet=True), time.time()
    metrics = kit.metrics(k)
    if metrics is None:
        raise ValueError("this needs a Prometheus with the workload's history, and none was found")
    s_ns, s_dep = suffering(symptom, namespace, deployment)
    span = max(0.5, min(float(hours), 72)) * 3600
    step = max(30.0, span / 720)
    end = now - now % step
    begin = end - span
    sets = [i for ns in {namespace, s_ns} for i in _items(k.apps.list_namespaced_replica_set(ns))]
    rolled = rollouts(sets, begin)
    mine = [r for r in rolled if r["namespace"] == namespace and r["deployment"] == deployment]
    entity = k8s_entity_id(s_ns, s_dep)
    times = [begin + i * step for i in range(int(round(span / step)) + 1)]
    start, used, any_data = None, metric or CANDIDATES[0], False
    for name in ([metric] if metric else CANDIDATES):
        values = _series(metrics, entity, name, begin, end, step)
        any_data = any_data or any(v is not None for v in values)
        start = onset(times, values, FLOOR.get(name, 0.0), step)
        if start is not None:
            used = name
            break
    if not any_data:
        raise ValueError(f"Prometheus has no {metric.replace('_', ' ') if metric else 'error, latency or restart'} history for "
                         f"{s_ns}/{s_dep}, so nothing can be said")
    # the rollout nearest before the trouble; without one, the first after it (then time alone clears it)
    before = [r for r in mine if start is None or r["at"] <= start.surely + 30]
    rollout = before[-1] if before else (mine[0] if mine else None)
    compared = None
    if rollout and rollout["previous_hash"] and (s_ns, s_dep) == (namespace, deployment) and start is not None:
        lo, hi = rollout["at"], min(end, rollout["at"] + OVERLAP_SECONDS)
        if hi - lo >= 120:
            fine = max(15.0, (hi - lo) / 120)
            old, new = (_series(metrics, entity, used, lo, hi, fine, (deployment, h))
                        for h in (rollout["previous_hash"], rollout["hash"]))
            compared = side_by_side(old, new, FLOOR.get(used, 0.0))
    words = f"{hours:g} hours"
    found = judge(rollout, start, compared, metric=used, symptom=f"{s_ns}/{s_dep}", mine=f"{namespace}/{deployment}", window=words)
    suspects = []
    if start is not None:
        lo = start.earliest - SUSPECT_SECONDS
        suspects = [{"what": f"rollout of {r['namespace']}/{r['deployment']}: {'; '.join(r['words'])}", "at": _clock(r["at"]),
                     "before_it_started": _mins(start.surely - r["at"])}
                    for r in rolled if lo <= r["at"] <= start.surely and (r["namespace"], r["deployment"]) != (namespace, deployment)]
        suspects += _recorded(lo, start.surely)
    return {**found, "metric": used, "other_suspects": suspects[:8],
            "limits": LIMITS + (["Old and new pods share the same databases and neighbours, so the side-by-side comparison can "
                                 "accuse a version but not clear it."] if compared else [])}


def _recorded(lo: float, hi: float) -> list[dict]:
    """Changes Sniffdog itself recorded (the undo timer, tunes, tests) in the hour before it started."""
    try:
        from .timeline_cli import events

        return [{"what": f"{e['workload']}: {e['words']}" + (f" (by @{e['by']})" if e.get("by") else ""), "at": _clock(e["at"]),
                 "before_it_started": _mins(hi - e["at"])}
                for e in events(lo) if e.get("kind") != "death" and lo <= (e.get("at") or 0) <= hi]
    except Exception:  # noqa: BLE001 - no journal yet: the rollouts are the suspects
        return []
