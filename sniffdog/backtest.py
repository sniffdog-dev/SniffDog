"""Backtest a memory limit against what already happened, the way a trader tests a strategy on last year's prices.

"It is out of memory, so raise the limit" is the fix every agent reaches for, and on a leak it is no fix: the same death,
later. The last days already hold the answer. Each life of each container (from one restart to the next) is replayed
against the proposed limit:

* a death by leak (memory climbing steadily to the limit) would have come anyway; the replay says how much later;
* a sudden death is *unknown*: the kill cut the spike off, so nobody can read how high it wanted to go. The replay says
  that instead of counting it as prevented, and names the size that leaves twice the room the spike had: less than that is
  the same death at the next peak;
* a lower limit is checked against every peak that was survived: the kills it would have caused.

It changes nothing, needs no approval and takes seconds. It is a filter for bad ideas, not a proof of good ones: a runtime
that sizes its heap from the limit (the JVM, Go with GOMEMLIMIT) behaves differently under another one. A test on copies in a
quiet hour does not show a spike either: only the next peak does.
"""

from __future__ import annotations

import math
import statistics
import time
from dataclasses import dataclass

MAX_POINTS = 8000  # Prometheus answers at most 11,000 per series


@dataclass
class Life:
    """One container from start to restart (or to now): its memory, and how it ended."""

    values: list[float]
    limit: float | None
    ended: str  # oom | other | alive


def lives(memory: list[float | None], restarts: list[float | None], limits: list[float | None],
          oom: list[float | None]) -> list[Life]:
    """Cut one pod's container history at its restarts. A death counts as out of memory when Kubernetes said so."""
    out: list[Life] = []
    current: list[float] = []
    limit = next((v for v in limits if v is not None), None)
    last: float | None = None

    def close(ended: str) -> None:
        nonlocal current
        if current:
            out.append(Life(current, limit, ended))
        current = []

    for i, value in enumerate(memory):
        count = restarts[i] if i < len(restarts) else None
        if count is not None and last is not None and count > last:
            near = [v for v in oom[max(0, i - 1):i + 4] if v is not None]
            close("oom" if any(v > 0 for v in near) else "other")
        last = count if count is not None else last
        if i < len(limits) and limits[i] is not None:
            limit = limits[i]
        if value is not None:
            current.append(value)
    close("alive")
    return out


def climb(values: list[float], limit: float, near: float = 0.7) -> float | None:
    """The steady climb per reading of a leak, or None when memory was not climbing steadily: a straight line through the
    last 60% of the life that explains at least 80% of its movement, rises by a tenth of the limit, and ends near it (at ``near`` of the limit or above)."""
    tail = values[int(len(values) * 0.4):]
    if len(tail) < 8 or tail[-1] < near * limit:
        return None
    n, mx, my = len(tail), (len(tail) - 1) / 2, statistics.fmean(tail)
    sxx = sum((i - mx) ** 2 for i in range(n))
    sxy = sum((i - mx) * (v - my) for i, v in enumerate(tail))
    syy = sum((v - my) ** 2 for v in tail)
    if syy <= 0:
        return None
    slope = sxy / sxx
    if slope <= 0 or slope * n < 0.1 * limit or sxy * sxy / (sxx * syy) < 0.8:
        return None
    return slope


def enough(life: Life) -> int:
    """The limit (MiB) with twice the room above everyday use that a sudden kill had, and never just a little more."""
    old = life.limit or max(life.values)
    want = max(old + 100, 1.2 * old, old + (old - min(old, statistics.median(life.values))))
    step = 64 if want <= 1024 else 256
    return math.ceil(want / step) * step


def replay(all_lives: list[Life], new_limit: float, step: float) -> dict:
    """What each life would have done under ``new_limit`` (MiB)."""
    r = {"deaths": 0, "oom": 0, "other_deaths": 0, "still_dies": 0, "only_later": 0, "unknown": 0, "new_kills": 0,
         "close_calls": 0, "highest_survived_mi": 0.0}
    later: list[float] = []
    for life in all_lives:
        peak = max(life.values)
        if life.ended != "alive":
            r["deaths"] += 1
        if life.ended != "oom":
            r["other_deaths"] += life.ended == "other"
            r["highest_survived_mi"] = max(r["highest_survived_mi"], round(peak, 1))
            if peak >= new_limit:
                r["new_kills"] += 1
            elif peak >= 0.9 * new_limit:
                r["close_calls"] += 1
            continue
        r["oom"] += 1
        old = life.limit or peak
        if new_limit <= old:
            r["still_dies"] += 1
            continue
        slope = climb(life.values, old)
        if slope is None:
            r["unknown"] += 1
            r["enough_mi"] = max(r.get("enough_mi", 0), enough(life))
        else:
            r["only_later"] += 1
            later.append((new_limit - old) / slope * step / 3600)
    if later:
        r["later_hours"] = round(statistics.median(later), 1)
    return r


def _times(n: int, word: str = "time") -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def sentence(r: dict, new: float, old: float | None, days: float) -> tuple[str, str]:
    """(verdict, what it says). verdict: buys_time | still_dies | too_small | unknown | would_kill | looks_safe | not_memory."""
    window, to = f"the last {days:g} days", f"{new:g}Mi"
    if r["only_later"] and r["only_later"] >= r["unknown"]:
        rest = (f" The other {r['unknown']} were sudden, and how high memory wanted to go is not known." if r["unknown"] else "")
        return "buys_time", (f"This buys time, it is not a fix: {r['only_later']} of {_times(r['oom'], 'memory kill')} in {window} "
                             f"were a steady climb to the limit. With {to} each would have come about {r['later_hours']:g} hours "
                             f"later.{rest} Look for the leak.")
    if r["still_dies"]:
        return "still_dies", (f"{to} is not above the limit it died at: all {_times(r['still_dies'], 'memory kill')} in {window} would "
                              "have happened again.")
    if r["unknown"]:
        sudden = f"{_times(r['unknown'], 'memory kill')} in {window} came suddenly, and the kill cut off how high memory wanted to go"
        if new < r["enough_mi"]:
            return "too_small", (f"Probably too small: {sudden}. {to} leaves little more room than it died with. Use at least "
                                 f"{r['enough_mi']}Mi, or lower what the program keeps in memory.")
        return "unknown", (f"History can't say for sure: {sudden}. {to} leaves at least twice the room it had. Whether that is "
                           "enough shows at the next peak, not in a quiet test.")
    if r["new_kills"]:
        return "would_kill", (f"Too low: with {to}, {_times(r['new_kills'], 'container')} that lived through {window} would have been killed "
                              f"(the highest survived {r['highest_survived_mi']:g}Mi).")
    if r["deaths"]:
        return "not_memory", (f"None of the {_times(r['deaths'], 'death')} in {window} was out of memory, so the memory limit is not what "
                              "to change.")
    room = f", with {_times(r['close_calls'], 'close call')} above 90% of it" if r["close_calls"] else ""
    return "looks_safe", (f"Nothing in {window} would have hit {to}{room} (the highest was {r['highest_survived_mi']:g}Mi). "
                          + ("It costs more memory and prevents nothing that happened." if old and new > old else
                             "History has no objection; traffic it has not seen yet might."))


def mebibytes(quantity: str) -> float:
    from backend.harness.casualties import mebibytes as mi

    value = mi(str(quantity).strip())
    if not value or value <= 0:
        raise ValueError(f"{quantity!r} is not a memory size (write it like 512Mi)")
    return value


# what the person should hear before testing a size, and the sizes not worth a test
OBJECTIONS = ("buys_time", "still_dies", "too_small", "would_kill", "not_memory")
POINTLESS = ("still_dies", "too_small", "would_kill")


def memory_limit(namespace: str, deployment: str, limit: str, container: str = "", days: float = 7) -> dict:
    """Replay the last days of one Deployment's container against another memory limit."""
    from backend.harness.views import as_dict

    from . import kit
    from backend.harness.kinds import pod_names

    from .brief_cli import _lv

    new = mebibytes(limit)
    k, now = kit.kube(quiet=True), time.time()
    metrics = kit.metrics(k)
    if metrics is None:
        raise ValueError("a backtest needs a Prometheus with the workload's history, and none was found")
    if not container:
        dep = as_dict(k.apps.read_namespaced_deployment(deployment, namespace))
        names = [c["name"] for c in dep["spec"]["template"]["spec"]["containers"]]
        if len(names) > 1:
            raise ValueError(f"say which container: {', '.join(names)}")
        container = names[0]
    span = max(0.1, min(float(days), 30)) * 86400
    step = max(60.0, span / MAX_POINTS)
    end = now - now % step
    start = end - span
    sel = f'namespace="{_lv(namespace)}",pod=~"{pod_names(deployment)}",container="{_lv(container)}"'

    def by_pod(query: str) -> dict[str, list[float | None]]:
        return {labels.get("pod", ""): vals for labels, vals in metrics.range_all(query, start, end, step)}

    memory = by_pod(f"max by (pod) (container_memory_working_set_bytes{{{sel}}}) / 1048576")
    if not memory:
        raise ValueError(f"Prometheus has no memory history for {namespace}/{deployment}, container {container}")
    restarts = by_pod(f"max by (pod) (kube_pod_container_status_restarts_total{{{sel}}})")
    limits = by_pod(f'max by (pod) (kube_pod_container_resource_limits{{{sel},resource="memory"}}) / 1048576')
    oom = by_pod(f'max by (pod) (kube_pod_container_status_last_terminated_reason{{{sel},reason="OOMKilled"}})')
    found: list[Life] = []
    for pod, vals in memory.items():
        found += lives(vals, restarts.get(pod, []), limits.get(pod, []), oom.get(pod, []))
    old = next((life.limit for life in reversed(found) if life.limit), None)
    r = replay(found, new, step)
    seen = sum(1 for vals in memory.values() for v in vals if v is not None) * step / 86400
    verdict, says = sentence(r, new, old, round(span / 86400, 1))
    notes = ["It replays what was recorded. A runtime that sizes itself from the limit (JVM, Go with GOMEMLIMIT) would have "
             "behaved differently."]
    if not restarts:
        notes.append("Restart counts were not recorded (kube-state-metrics), so deaths could not be told apart from quiet.")
    return {"verdict": verdict, "sentence": says, "workload": f"{namespace}/{deployment}", "container": container,
            "limit_now_mi": round(old, 1) if old else None, "limit_tested_mi": round(new, 1), **r,
            "pods": len(memory), "pod_days_replayed": round(seen, 1), "notes": notes}
