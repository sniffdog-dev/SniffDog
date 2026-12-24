"""Did a shipped fix hold when it mattered? A test on a copy in a quiet hour cannot show the next rush; the rush itself can.

After a fix for a crash has shipped, this reads what Prometheus recorded and compares two things: the traffic the service
was carrying when it used to die, and what it has carried since. It says "held" only when the service has carried about that
much again, for longer than it used to survive it, without a restart and with memory to spare. A service that dies within seconds
takes the record of its rush with it: when the traffic at its deaths was no higher than usual, traffic proves nothing, and
only going past the memory it used to run out of, a bigger rush than ever recorded, or time does. Until then it says how far
it has come. It reads only, and what it found is kept with the fix, so nothing is measured twice.
"""

from __future__ import annotations

import statistics
import time

BEFORE = 3 * 86400.0  # how far back the deaths are looked for
WATCH = 14 * 86400.0  # how long after shipping
SOON = 600.0  # nothing to say before this
AROUND = 900.0  # seconds around a death in which its traffic is read
AS_MUCH = 0.95  # of the traffic it died in
BUSY = 0.8  # still the same rush
LONGER = 1.5  # times as long as it used to survive it
ROOM = 0.9  # of the memory limit: above it, surviving was luck
STANDS_OUT = 1.3  # times the usual traffic: below it, the traffic it died in does not explain the deaths
BIGGER = 1.5  # times the most traffic ever recorded before: a rush, whatever was recorded of the old one
DAY = 86400.0  # with nothing else to go by, every hour of the day has to have come by once
MAX_POINTS = 8000
MOST = 5  # fixes looked at in one go
CRASHES = ("memory_usage", "restart_count", "health")
WHEN = {"memory_usage": "ran out of memory"}


def _smooth(values: list[float | None]) -> list[float | None]:
    """The middle of every three readings: one odd reading is not a rush."""
    out: list[float | None] = []
    for i in range(len(values)):
        near = [v for v in values[max(0, i - 1):i + 2] if v is not None]
        out.append(statistics.median_low(near) if values[i] is not None and near else None)
    return out


def _runs(values: list[float | None], level: float) -> list[tuple[int, int]]:
    """[from, to) of every stretch at or above ``level``; a gap of one reading does not end it."""
    runs: list[tuple[int, int]] = []
    for i, v in enumerate(values):
        if v is None or v < level:
            continue
        if runs and i - runs[-1][1] <= 1:
            runs[-1] = (runs[-1][0], i + 1)
        else:
            runs.append((i, i + 1))
    return runs


def _episodes(deaths: list[float]) -> list[float]:
    """When each spell of dying began: deaths close together are one."""
    starts, last = [], None
    for d in sorted(deaths):
        if last is None or d - last > AROUND:
            starts.append(d)
        last = d
    return starts


def judge(before: list[float | None], deaths: list[float], after: list[float | None], later: list[float], step: float,
          after_step: float | None = None) -> dict:
    """Traffic before and after shipping, on regular grids, and the seconds into each at which it died.
    state: held | waiting | back | unknown. ``by``: what it rests on, the traffic | a bigger rush | time."""
    if later:
        return {"state": "back", "after_s": min(later)}
    old, new, after_step = _smooth(before), _smooth(after), after_step or step
    near = max(1, int(AROUND / step))
    seen = [v for d in deaths for v in old[max(0, int(d / step) - near):int(d / step) + near + 1] if v is not None]
    target = max(seen, default=0.0)
    if target <= 0 or not any(v is not None for v in new):
        return {"state": "unknown"}
    peak = max(v for v in new if v is not None)
    reached = {"reached_pct": round(100 * peak / target)}
    usual = [v for i, v in enumerate(old) if v is not None and all(abs(i * step - d) > AROUND for d in deaths)]
    if len(usual) < 10 or target < STANDS_OUT * statistics.median(usual):
        # it died at what looks like ordinary traffic: a leak, a bad release, or a rush over too fast to be recorded
        most = max(v for v in old if v is not None)
        if any(b - a >= 2 for a, b in _runs(new, BIGGER * most)):
            return {"state": "held", "by": "a bigger rush", "times": round(peak / most, 1), **reached}
        starts = _episodes(deaths)
        gaps = [b - a for a, b in zip([0.0, *starts], starts)]
        need = LONGER * max(gaps) if len(starts) >= 3 else DAY
        lived = sum(v is not None for v in new) * after_step
        return {"state": "held" if lived >= need and peak >= AS_MUCH * target else "waiting", "by": "time",
                "for_s": round(lived), "need_s": round(need), **reached}
    # how long it stood that traffic before it died: the shortest time, so that a slow death has to be outlived
    stood = []
    for d in deaths:
        at = int(d / step)
        run = next((r for r in reversed(_runs(old[:at + 1], BUSY * target)) if r[1] >= at - near), None)
        if run:
            stood.append(max(step, d - run[0] * step))
    need = LONGER * (min(stood) if stood else AROUND)
    longest = max(((b - a) * after_step for a, b in _runs(new, BUSY * target)
                   if any((v or 0) >= AS_MUCH * target for v in new[a:b])), default=0.0)
    return {"state": "held" if longest >= need else "waiting", "by": "the traffic", "for_s": round(longest), "need_s": round(need), **reached}


def _ago(seconds: float) -> str:
    if seconds < 5400:
        return f"{max(1, seconds / 60):.0f} min"
    return f"{seconds / 3600:.0f} hours" if seconds < 2 * 86400 else f"{seconds / 86400:.0f} days"


def _memory(peak: float | None, limit: float | None) -> str:
    return f"; memory peaked at {peak:.0f} of {limit:.0f}Mi" if peak and limit else ""


def _sentence(r: dict, metric: str) -> str:
    died = WHEN.get(metric, "crashed")
    if r["state"] == "back":
        return f"did not hold: it {'ran out of memory' if died != 'crashed' else 'restarted'} again {_ago(r['after_s'])} after it shipped"
    by, memory = r.get("by"), _memory(r.get("peak_mi"), r.get("limit_mi"))
    if r["state"] == "held":
        if by == "memory":
            return (f"held: it has used {r['peak_mi']:.0f}Mi, more than the {r['old_limit_mi']:.0f}Mi it used to run out of, "
                    f"without a restart; its limit is {r['limit_mi']:.0f}Mi")
        if by == "a bigger rush":
            return f"held: it has carried {r['times']:g} times the most traffic recorded before the fix, without a restart{memory}"
        if by == "time":
            return f"held: it has run for {_ago(r['for_s'])} without a restart, at the traffic it {died} in{memory}"
        return f"held: it has carried about as much traffic as when it {died}, without a restart{memory}"
    if r.get("tight"):
        what = f"it has run for {_ago(r['for_s'])}" if by == "time" else f"it got through the traffic it {died} in"
        return f"not proven yet: {what}, but {r['tight']}"
    if by == "time":
        return (f"not proven yet: the traffic recorded when it {died} was no higher than usual, so quiet hours prove nothing. "
                f"It has run for {_ago(r['for_s'])} of the {_ago(r['need_s'])} it needs")
    if r["reached_pct"] < 100 * AS_MUCH:
        return f"not proven yet: the busiest it has been since is {r['reached_pct']}% of the traffic it {died} in"
    return (f"not proven yet: it has carried the traffic it {died} in for {_ago(r['for_s'])}, and has to stand it for "
            f"{_ago(r['need_s'])}")


# ── from the records of this machine and of Prometheus ───────────────────────

def _shipped(now: float, cluster: str) -> list[dict]:
    """The last fix for a crash that shipped to each workload and was not put back, with its record in the fix memory."""
    from backend.harness import journal

    from . import guard_context as G

    rows = [r for r in journal._read_local(now - WATCH, None, None, None) if r["kind"] in ("referee.shipped", "referee.undone")]  # not what became of it
    last = {(r.get("namespace"), r.get("workload")): r for r in rows}  # oldest first: the newest stays
    out = []
    for r in sorted(last.values(), key=lambda r: -r["at"]):
        metric = (r.get("detail") or {}).get("metric") or ""
        if r["kind"] != "referee.shipped" or metric not in CRASHES or now - r["at"] < SOON:
            continue
        kept = G._rows(G._memory_path(), "SELECT a.id, a.detail, a.recurred_count FROM referee_submissions s JOIN attempts a "
                                         "ON a.id = s.contract_id WHERE s.id = ?", (r["ref"],))
        if not kept or kept[0]["recurred_count"]:
            continue  # not from here, or already known to be back
        detail = G._json(kept[0]["detail"], {})
        if cluster and detail.get("cluster") and detail["cluster"] != cluster:
            continue
        told = detail.get("held")
        out.append({**r, "metric": metric, "contract": kept[0]["id"], "held": told if isinstance(told, dict) else None})
    return out


def _deaths(prom, sel: str, metric: str, start: float, end: float, step: float) -> dict[str, tuple[list[float], float]]:
    """Per pod: the seconds into the window at which its containers restarted (for memory, only where that was the reason),
    and when it was last seen."""
    counts = prom.range_all(f"sum by (pod) (kube_pod_container_status_restarts_total{{{sel}}})", start, end, step)
    reasons: dict[str, set[str]] = {}
    if metric == "memory_usage":
        for labels, vals in prom.range_all("max by (pod, reason) (kube_pod_container_status_last_terminated_reason"
                                           f"{{{sel}}})", start, end, step):
            if any(vals):
                reasons.setdefault(labels.get("pod", ""), set()).add(labels.get("reason", ""))
    out: dict[str, tuple[list[float], float]] = {}
    for labels, vals in counts:
        pod, last = labels.get("pod", ""), None
        out[pod] = ([], max((i * step for i, v in enumerate(vals) if v is not None), default=0.0))
        for i, v in enumerate(vals):
            if v is not None and last is not None and v > last and "OOMKilled" in (reasons.get(pod) or {"OOMKilled"}):
                out[pod][0].append(i * step)
            last = v if v is not None else last
    return out


def _measure(prom, fix: dict, now: float) -> dict:
    from backend.harness.prometheus import _POD, k8s_entity_id, query_for

    from .backtest import climb

    at, step, workload = fix["at"], 60.0, (fix.get("detail") or {}).get("target") or fix["workload"]

    def fill(query: str) -> str:
        return query_for(query, fix["namespace"], workload)

    sel = fill(_POD)
    after_step = max(60.0, (now - at) / MAX_POINTS)
    old = _deaths(prom, sel, fix["metric"], at - BEFORE, at, step)
    deaths = sorted(d for found, _ in old.values() for d in found)
    if not deaths:
        return {"state": "unknown"}
    new = _deaths(prom, sel, fix["metric"], at, now, after_step)
    # The pods it replaced may still die while they go away. A fix is written down once its rollout is done, so its own pods
    # are there already at that moment: what tells the two apart is which of them stayed.
    later = [d for pod, (found, seen) in new.items() if pod not in old or seen > SOON for d in found]

    def one(query: str, start: float, end: float, by: float) -> list[float | None]:
        got = prom.range_all(query, start, end, by)
        return got[0][1] if got else []

    for query in (prom.query_for(k8s_entity_id(fix["namespace"], workload), "requests_per_second"),
                  f"sum(rate(container_network_receive_bytes_total{{{sel}}}[2m]))"):
        before = one(query, at - BEFORE, at, step) if query else []
        if any(before):
            r = judge(before, deaths, one(query, at, now, after_step), later, step, after_step)
            break
    else:
        r = judge([], deaths, [], later, step)
    if r["state"] in ("held", "waiting") and fix["metric"] == "memory_usage":
        ctr = sel + ',container!="",container!="POD"'
        used = one(f"max(max by (pod, container) (container_memory_working_set_bytes{{{ctr}}}) / on (pod, container) "
                   f'max by (pod, container) (kube_pod_container_resource_limits{{{sel},resource="memory"}}))', at, now, after_step)
        share = [v for v in used if v is not None]
        mem = [v for v in one(f"max(container_memory_working_set_bytes{{{ctr}}}) / 1048576", at, now, after_step) if v is not None]
        limit = f'max(kube_pod_container_resource_limits{{{sel},resource="memory"}}) / 1048576'
        cap = [v for v in one(limit, at, now, after_step) if v is not None]
        had = [v for v in one(limit, at - 3600, at - step, step) if v is not None]
        r.update(peak_mi=max(mem, default=None), limit_mi=cap[-1] if cap else None)
        raised = had and cap and cap[-1] > 1.01 * had[-1]
        if raised and mem and max(mem) > had[-1]:  # with the old limit it would be dead: no traffic says it more plainly
            r.update(state="held", by="memory", old_limit_mi=had[-1])
        elif raised and mem and r["state"] == "held" and max(mem) < AS_MUCH * had[-1]:
            r.update(state="waiting", tight=f"its memory has only reached {max(mem):.0f}Mi, and it used to run out at {had[-1]:.0f}Mi")
        if r["state"] != "held":
            return r
        if share and max(share) >= ROOM:
            r.update(state="waiting", tight=f"it used {100 * max(share):.0f}% of its memory limit")
        elif mem and cap and climb(mem, cap[-1], near=0.0) is not None:
            r.update(state="waiting", tight="its memory is still climbing")
    return r


def _keep(contract: str, held: dict) -> None:
    from backend.harness.memory import FixMemory

    from . import guard_context as G

    memory = FixMemory(G._memory_path())
    try:
        memory.annotate(contract, "held", held)
    finally:
        memory.close()


def check(prom, now: float | None = None, cluster: str = "") -> list[dict]:
    """Every shipped fix for a crash and where it stands. ``new``: a person has not been told yet. Never raises."""
    from . import settings

    out, now = [], now or time.time()
    if not settings.on("held"):
        return []
    try:
        fixes = _shipped(now, cluster)
    except Exception:  # noqa: BLE001 - what it says is extra: a brief never fails over it
        return []
    for fix in fixes[:MOST]:
        row = {"id": fix["ref"], "ref": f"{fix['namespace']}/{fix['workload']}", "contract": fix["contract"], "shipped_at": fix["at"]}
        if fix["held"]:
            out.append({**row, **fix["held"], "state": "held", "new": not fix["held"].get("told")})
            continue
        if prom is None:
            continue
        try:
            r = _measure(prom, fix, now)
            if r["state"] == "unknown":
                continue
            r["sentence"] = _sentence(r, fix["metric"])
            if r["state"] == "held":
                _keep(fix["contract"], {k: r[k] for k in ("sentence", "reached_pct")} | {"at": now})
            elif r["state"] == "back":
                from .brief_cli import _keep_the_lesson

                _keep_the_lesson(fix["ref"], fix["at"], fix["at"] + r["after_s"])
            if r["state"] in ("held", "back"):  # into the history once, where teammates read it too
                from backend.harness import journal

                journal.write(f"referee.{r['state']}", r["sentence"], ref=fix["ref"], namespace=fix["namespace"], workload=fix["workload"],
                              detail={"metric": fix["metric"], **({"target": t} if (t := (fix.get("detail") or {}).get("target")) else {})},
                              at=now)
        except Exception:  # noqa: BLE001
            continue
        out.append({**row, **r, "new": r["state"] in ("held", "back")})
    return out


def told(rows: list[dict]) -> None:
    """A person has seen these: good news is told once."""
    for r in rows:
        if r.get("state") == "held" and r.get("new"):
            try:
                _keep(r["contract"], {k: r[k] for k in ("sentence", "reached_pct", "at") if k in r} | {"told": True})
            except Exception:  # noqa: BLE001 - then it is told twice
                continue


def can_watch() -> bool:
    """Whether there is a Prometheus here to watch a shipped fix with."""
    from . import kit, settings

    try:
        return settings.on("held") and kit.metrics(kit.kube(quiet=True)) is not None
    except (Exception, SystemExit):  # noqa: BLE001
        return False
