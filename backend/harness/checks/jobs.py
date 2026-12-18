"""Jobs, CronJobs and autoscaling: Jobs that failed or keep failing, CronJobs that miss their schedule or pile up, and
HorizontalPodAutoscalers that cannot read metrics or have run out of room.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from ..casualties import ts
from .base import Finding, Snapshot, check, condition, event_time, name, namespace, spec, status
from .rollouts import Ix, cut, dominant, owners, plural, pod_failure, pod_ref, rollup, when

JOB_WHY = {
    "oom": "their containers were killed for running out of memory",
    "crash": "their containers exited with an error",
    "evicted": "the node evicted them",
    "image": "their image cannot be pulled",
    "config": "something they refer to is missing",
    "unschedulable": "they could not be scheduled",
    "liveness": "their liveness probe killed them",
    "probe": "their readiness probe never passed",
    "volume": "they could not get their volume",
    "deadline": "they ran past their deadline",
}


# ── reading cron schedules ───────────────────────────────────────────────────

_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}


def _field(text: str, lo: int, hi: int, names: dict[str, int] | None = None) -> set[int] | None:
    def num(x: str) -> int:
        return (names or {}).get(x.lower()) if (names or {}).get(x.lower()) is not None else int(x)

    out: set[int] = set()
    for part in text.split(","):
        step = 1
        has_step = "/" in part
        if has_step:
            part, s = part.split("/", 1)
            step = int(s)
        if part in ("*", "?"):
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            a, b = num(x), num(y)
        else:
            a = num(part)
            b = hi if has_step else a
        if not (lo <= a <= b <= hi) or step < 1:
            return None
        out |= set(range(a, b + 1, step))
    return out


def _parse(schedule: str):
    parts = _MACROS.get((schedule or "").strip().lower(), schedule or "").split()
    if len(parts) != 5:
        return None
    try:
        minute, hour = _field(parts[0], 0, 59), _field(parts[1], 0, 23)
        dom, month = _field(parts[2], 1, 31), _field(parts[3], 1, 12, _MONTHS)
        dow = _field(parts[4], 0, 7, _DAYS)
    except (ValueError, TypeError):
        return None
    if None in (minute, hour, dom, month, dow):
        return None
    dow = {d % 7 for d in dow}
    return minute, hour, dom, month, dow, parts[2][0] in "*?", parts[4][0] in "*?"


def _day_ok(p, d) -> bool:
    _, _, dom, month, dow, dom_star, dow_star = p
    if d.month not in month:
        return False
    by_dom, by_dow = d.day in dom, (d.weekday() + 1) % 7 in dow
    return (by_dom and by_dow) if (dom_star or dow_star) else (by_dom or by_dow)


def _zone(tz: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz or "UTC")
    except Exception:  # noqa: BLE001 - unknown zone or no tz database: the caller treats it as "cannot tell"
        return None


def next_run(schedule: str, after: float, tz: str = "UTC") -> float | None:
    """The first time after ``after`` that a cron schedule fires, or None if it cannot be read or never fires."""
    p, zone = _parse(schedule), _zone(tz)
    if p is None or zone is None:
        return None
    start = datetime.fromtimestamp(after, zone)
    for add in range(1500):
        day = (start + timedelta(days=add)).date()
        if not _day_ok(p, day):
            continue
        for h in sorted(p[1]):
            for m in sorted(p[0]):
                at = datetime(day.year, day.month, day.day, h, m, tzinfo=zone).timestamp()
                if at > after:
                    return at
    return None


def _fires_at(schedule: str, at: float, tz: str) -> bool:
    p, zone = _parse(schedule), _zone(tz)
    if p is None or zone is None:
        return False
    d = datetime.fromtimestamp(at, zone)
    return d.minute in p[0] and d.hour in p[1] and _day_ok(p, d.date())


# ── Jobs ─────────────────────────────────────────────────────────────────────


def job_done(job: dict) -> str:
    """ "failed", "complete" or "" (still running, suspended or not started)."""
    for kind, word in (("Failed", "failed"), ("Complete", "complete")):
        if condition(job, kind).get("status") == "True":
            return word
    return ""


def _pods_of(ix: Ix, job: dict) -> list[dict]:
    return ix.by_owner.get((namespace(job), "Job", name(job)), [])


def job_pod_cause(ix: Ix, pod: dict) -> tuple[str, str] | None:
    """(kind, detail) for why one Job pod failed or is not working."""
    st = status(pod)
    if st.get("phase") != "Failed":
        return pod_failure(ix, pod)
    if st.get("reason") == "Evicted":
        return "evicted", cut(f"Evicted: {st.get('message')}")
    if st.get("reason") == "DeadlineExceeded":
        return "deadline", cut(st.get("message") or "the pod ran past its deadline")
    for cs in (st.get("initContainerStatuses") or []) + (st.get("containerStatuses") or []):
        t = (cs.get("state") or {}).get("terminated") or {}
        if t.get("reason") == "OOMKilled":
            return "oom", f"{cs.get('name')}: OOMKilled (exit {t.get('exitCode')})"
        if t.get("exitCode") not in (0, None):
            # the termination message is the program's own words and can hold a credential: the reason is enough
            return "crash", f"{cs.get('name')}: exit code {t.get('exitCode')} ({t.get('reason') or 'Error'})"
    return None


def _job_command(kind: str | None, ns: str, pod: str) -> str:
    if not pod:
        return f"kubectl -n {ns} get pods"
    return f"kubectl -n {ns} logs {pod}" if kind in ("crash", "oom") else f"kubectl -n {ns} describe pod {pod}"


def _family(job_name: str) -> str:
    """ "migrate-2" and "migrate-1" are runs of the same Job."""
    return re.sub(r"-[a-z0-9]{1,10}$", "", job_name)


@check("jobs", needs=("jobs",), rank=70)
def job_failed(snap: Snapshot):
    """Jobs that failed in the last day (BackoffLimitExceeded, DeadlineExceeded...), with why their pods failed.
    CronJob runs are the CronJob's business."""
    ix = Ix(snap)
    crons = {(namespace(c), name(c)) for c in snap.get("cronjobs")}
    later_ok = defaultdict(list)  # (namespace, family) -> creation times of Jobs that completed
    for jb in snap.get("jobs"):
        if job_done(jb) == "complete":
            later_ok[(namespace(jb), _family(name(jb)))].append(when(jb) or 0)
    hits = []
    for jb in snap.get("jobs"):
        if job_done(jb) != "failed" or any(
            o.get("kind") == "CronJob" and (namespace(jb), o.get("name")) in crons for o in owners(jb)
        ):
            continue
        cond = condition(jb, "Failed")
        end = ts(cond.get("lastTransitionTime"))
        if end and snap.now - end > 86400:
            continue
        reason = cond.get("reason") or "Failed"
        causes = [(f[0], f[1], name(p)) for p in _pods_of(ix, jb) if (f := job_pod_cause(ix, p))]
        kind, details, example = dominant(causes) if causes else (None, [], "")
        if reason == "DeadlineExceeded":
            lead = "it ran past its activeDeadlineSeconds"
        elif reason == "BackoffLimitExceeded":
            lead = f"it hit its backoff limit after {status(jb).get('failed') or 'several'} failed pods"
        else:
            lead = f"it failed ({reason})"
        why = JOB_WHY.get(kind or "", "")
        r = f"{namespace(jb)}/job/{name(jb)}"
        # failing now for an hour or less is a risk; later it is history, and so is a Job that was run again and worked
        retried = any(t > (when(jb) or 0) for t in later_ok.get((namespace(jb), _family(name(jb))), []))
        recent = bool(end) and snap.now - end <= 3600 and not retried
        hits.append(
            (
                f"{reason}/{kind}",
                f"failed: {lead.split(' after')[0]}" + (f" ({why})" if why else ""),
                Finding(
                    "job_failed",
                    "jobs",
                    "at_risk" if recent else "notice",
                    r,
                    f"Job {namespace(jb)}/{name(jb)} failed: {lead}" + (f" ({why})" if why else ""),
                    (
                        f"The Job controller stopped it: {cond.get('message') or reason}. "
                        + (f"Its pods failed because {why}." if why else "No pod is left to say why.")
                    ),
                    "Fix what the pod error says, then run the Job again (a failed Job does not retry by itself)."
                    if kind != "oom"
                    else "Raise the container's memory limit or reduce what the Job loads, then run it again.",
                    _job_command(kind, namespace(jb), example),
                    ([cond.get("message") or reason] + details)[:5],
                    end,
                    affects=status(jb).get("failed") or 0,
                    namespaces=[namespace(jb)],
                    covers={pod_ref(p) for p in _pods_of(ix, jb)},
                ),
            )
        )
    return rollup(hits, "Jobs")


def _sick_node(node: dict) -> str:
    """Why a node is in trouble, or ""."""
    if condition(node, "Ready").get("status") != "True":
        return "not Ready"
    return next(
        (t for t in ("MemoryPressure", "DiskPressure", "PIDPressure") if condition(node, t).get("status") == "True"), ""
    )


def _memory_unlimited(jb: dict) -> bool:
    containers = ((spec(jb).get("template") or {}).get("spec") or {}).get("containers") or []
    return any(not ((c.get("resources") or {}).get("limits") or {}).get("memory") for c in containers)


def _runaway(ix: Ix) -> list[tuple[dict, list[dict], dict[str, str]]]:
    """Jobs whose own pods were OOM-killed or evicted on at least two nodes that are under pressure or not Ready. A
    pod merely sitting on a dead node is no evidence: a zone outage strands healthy Jobs too."""
    out = []
    for jb in ix.snap.get("jobs"):
        if job_done(jb) or spec(jb).get("suspend"):
            continue
        pods = _pods_of(ix, jb)
        sick = {
            n: _sick_node(ix.nodes[n])
            for n in {ix.pod_node(p) for p in pods if ix.pod_node(p)}
            if n in ix.nodes and _sick_node(ix.nodes[n])
        }
        bad = []
        for p in pods:
            st = status(p)
            killed = st.get("phase") == "Failed" and (
                st.get("reason") == "Evicted"
                or any(
                    (((cs.get("state") or {}).get("terminated") or {}).get("reason") == "OOMKilled")
                    for cs in st.get("containerStatuses") or []
                )
            )
            if killed and ix.pod_node(p) in sick:
                bad.append(p)
        if len(bad) >= 3 and len({ix.pod_node(p) for p in bad}) >= 2:
            out.append((jb, bad, sick))
    return out


@check("jobs", needs=("jobs", "pods", "nodes"), rank=15)
def job_runaway(snap: Snapshot):
    """A Job whose pods were evicted, killed or stranded on several nodes that are under pressure or not Ready: it is
    using up nodes. (Why each node suffered is the nodes' side.)"""
    ix, out = Ix(snap), []
    for jb, bad, sick in _runaway(ix):
        nodes = sorted({ix.pod_node(p) for p in bad if ix.pod_node(p)})
        st = status(jb)
        r = f"{namespace(jb)}/job/{name(jb)}"
        unlimited = _memory_unlimited(jb)
        cause = (
            "Its containers have no memory limit, so one pod can use up a whole node, and each failure puts the next "
            "pod on another node. "
            if unlimited
            else "Its pods are evicted or killed on one node after another, each time by the node running short of "
            "resources. "
        )
        out.append(
            Finding(
                "job_runaway",
                "jobs",
                "broken",
                r,
                f"Job {namespace(jb)}/{name(jb)} keeps failing across {len(nodes)} nodes, which are under pressure or "
                f"not Ready",
                cause + "Likely this Job is what is wearing the nodes down; the Job controller replaces each lost pod.",
                f"Stop it first (suspend the Job: kubectl -n {namespace(jb)} patch job {name(jb)} -p "
                '\'{"spec":{"suspend":true}}\'), then set a memory limit and request on its containers.',
                f"kubectl -n {namespace(jb)} describe job {name(jb)}",
                [
                    f"Job status: {st.get('failed') or 0} failed, {st.get('active') or 0} active",
                    "nodes: " + ", ".join(f"{n} ({sick.get(n) or 'ok'})" for n in nodes[:4]),
                ]
                + [f"{name(p)}: {(status(p).get('reason') or status(p).get('phase'))}" for p in bad[:2]],
                when(jb),
                affects=len(nodes),
                namespaces=[namespace(jb)],
                covers={pod_ref(p) for p in bad},
            )
        )
    return out


@check("jobs", needs=("jobs",), rank=70)
def job_retrying(snap: Snapshot):
    """A Job that has already failed several times and is about to run out of retries."""
    ix = Ix(snap)
    runaway = {id(jb) for jb, _, _ in _runaway(ix)} if snap.get("nodes") else set()
    hits = []
    for jb in snap.get("jobs"):
        if job_done(jb) or spec(jb).get("suspend") or id(jb) in runaway:
            continue
        failed = status(jb).get("failed") or 0
        limit = 6 if spec(jb).get("backoffLimit") is None else spec(jb)["backoffLimit"]
        if failed < max(3, (limit + 1) // 2) or failed >= limit:
            continue
        causes = [(f[0], f[1], name(p)) for p in _pods_of(ix, jb) if (f := job_pod_cause(ix, p))]
        kind, details, example = dominant(causes) if causes else (None, [], "")
        why = JOB_WHY.get(kind or "", "")
        r = f"{namespace(jb)}/job/{name(jb)}"
        hits.append(
            (
                str(kind),
                "keep failing and are about to give up" + (f": {why}" if why else ""),
                Finding(
                    "job_retrying",
                    "jobs",
                    "at_risk",
                    r,
                    f"Job {namespace(jb)}/{name(jb)} has failed {failed} times and keeps retrying; it fails for good "
                    f"after {limit}",
                    (
                        f"Its pods fail because {why}."
                        if why
                        else "Its pods keep failing and the cause is not in their status."
                    )
                    + " Every retry uses a node for nothing until the cause is fixed.",
                    "Read the failing pod's log and fix the cause before the retries run out.",
                    _job_command(kind, namespace(jb), example),
                    ([f"{failed} failed pods, backoffLimit {limit}"] + details)[:5],
                    when(jb),
                    affects=failed,
                    namespaces=[namespace(jb)],
                    covers={pod_ref(p) for p in _pods_of(ix, jb) if job_pod_cause(ix, p)},
                ),
            )
        )
    return rollup(hits, "Jobs")


# ── CronJobs ─────────────────────────────────────────────────────────────────


def _cron_jobs(snap: Snapshot) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for jb in snap.get("jobs"):
        for o in owners(jb):
            if o.get("kind") == "CronJob":
                out[(namespace(jb), o.get("name") or "")].append(jb)
    return out


_SCHEDULE_REJECTED = {
    "UnparseableSchedule",
    "UnParseableCronJobSchedule",
    "InvalidSchedule",
    "UnknownTimeZone",
    "FailedNeedsStart",
}  # what the CronJob controller says when it cannot use a schedule or a time zone


def _ago(seconds: float) -> str:
    return f"{int(seconds // 3600)} h" if seconds >= 7200 else f"{int(seconds // 60)} min"


def prev_run(schedule: str, before: float, tz: str = "UTC") -> float | None:
    """The latest time at or before ``before`` that a cron schedule fires, or None."""
    p, zone = _parse(schedule), _zone(tz)
    if p is None or zone is None:
        return None
    start = datetime.fromtimestamp(before, zone)
    for sub in range(1500):
        day = (start - timedelta(days=sub)).date()
        if not _day_ok(p, day):
            continue
        for h in sorted(p[1], reverse=True):
            for m in sorted(p[0], reverse=True):
                at = datetime(day.year, day.month, day.day, h, m, tzinfo=zone).timestamp()
                if at <= before:
                    return at
    return None


@check("jobs", needs=("cronjobs", "jobs"), rank=70)
def cronjob_missing_schedule(snap: Snapshot):
    """CronJobs that are not suspended and have not started the run that is due, with the explanation if any. Like the
    controller, only the latest due time counts, and one older than startingDeadlineSeconds is skipped on purpose."""
    owned = _cron_jobs(snap)
    cron_events: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for e in snap.get("events"):
        about = e.get("involvedObject") or e.get("regarding") or {}
        if (
            about.get("kind") == "CronJob"
            and e.get("reason") in _SCHEDULE_REJECTED
            and event_time(e) >= snap.now - 86400
        ):
            cron_events[(about.get("namespace") or "", about.get("name") or "")].append(e)
    hits = []
    for c in snap.get("cronjobs"):
        sp, st = spec(c), status(c)
        if sp.get("suspend") or not sp.get("schedule") or snap.now - (when(c) or snap.now) < 600:
            continue
        r = f"{namespace(c)}/cronjob/{name(c)}"
        bad = max(cron_events.get((namespace(c), name(c)), []), key=event_time, default=None)
        if bad:
            hits.append(
                (
                    "parse",
                    "cannot be scheduled: the controller rejects the schedule",
                    Finding(
                        "cronjob_missing_schedule",
                        "jobs",
                        "broken",
                        r,
                        f"CronJob {namespace(c)}/{name(c)} is not running because its schedule or time zone "
                        "cannot be used",
                        "The CronJob controller reports that it cannot work out when to start it.",
                        "Fix spec.schedule (five cron fields or a macro such as @daily) and check spec.timeZone.",
                        f"kubectl -n {namespace(c)} describe cronjob {name(c)}",
                        [cut(bad.get("message"))],
                        when(c),
                        namespaces=[namespace(c)],
                    ),
                )
            )
            continue
        tz = sp.get("timeZone") or "UTC"
        last = ts(st.get("lastScheduleTime"))
        base = last or when(c)
        if not base or (last and not _fires_at(sp["schedule"], last, tz)):
            continue  # unknown time zone of the controller: cannot tell
        latest = prev_run(sp["schedule"], snap.now, tz)
        if latest is None or latest <= base:
            continue  # nothing has been due since the last run
        deadline = sp.get("startingDeadlineSeconds")
        if deadline is not None and snap.now - latest > deadline:
            continue  # too late to start: the controller skips it, as asked
        first = next_run(sp["schedule"], base, tz)
        late = snap.now - latest
        if last:
            # the latest run is late, or several were due and none started (a frequent schedule that stopped)
            if late < 600 and not (first and first < latest and snap.now - first >= 600):
                continue
        elif not first or snap.now - first < 86400:  # never scheduled: its time zone is unconfirmed, a day must pass
            continue
        due = first if (first and first < latest) else latest
        missed, t = 0, first
        while t and t <= snap.now and missed < 10:
            missed, t = missed + 1, next_run(sp["schedule"], t, tz)
        active = [a.get("name") for a in st.get("active") or []]
        running = [jb for jb in owned.get((namespace(c), name(c)), []) if name(jb) in active and not job_done(jb)]
        wait = snap.now - due
        if sp.get("concurrencyPolicy") == "Forbid" and running:
            oldest = min(running, key=lambda jb: ts(status(jb).get("startTime")) or when(jb) or snap.now)
            hours = int((snap.now - (ts(status(oldest).get("startTime")) or when(oldest) or snap.now)) // 3600)
            hits.append(
                (
                    "forbid",
                    "skip their schedule because the previous run never finished",
                    Finding(
                        "cronjob_missing_schedule",
                        "jobs",
                        "broken" if missed >= 3 else "at_risk",
                        r,
                        f"CronJob {namespace(c)}/{name(c)} has missed {plural(missed, 'run')} "
                        f"({int(wait // 3600) or int(wait // 60)} {'h' if wait >= 3600 else 'min'}): "
                        "the previous run is still going",
                        f"concurrencyPolicy is Forbid and run {name(oldest)} has not finished, so no new run starts.",
                        "Find out why that run is slow or stuck (its pods), and delete it if it will not finish.",
                        f"kubectl -n {namespace(c)} get job {name(oldest)} -o wide",
                        [
                            f"the active run {name(oldest)} has been running for {hours} h",
                            f"a run was due {int(wait // 60)} min ago",
                        ],
                        due,
                        affects=1,
                        namespaces=[namespace(c)],
                    ),
                )
            )
        else:
            hits.append(
                (
                    "silent",
                    "have missed a run for no visible reason",
                    Finding(
                        "cronjob_missing_schedule",
                        "jobs",
                        "at_risk",
                        r,
                        f"CronJob {namespace(c)}/{name(c)} missed its schedule: "
                        + (
                            f"the latest run was due {_ago(late)} ago"
                            if late >= 600
                            else f"{plural(missed, 'run')} {'was' if missed == 1 else 'were'} missed, the first due "
                            f"{_ago(wait)} ago"
                        ),
                        "Nothing in the cluster explains it (it is not suspended or blocked by a running Job); likely "
                        "the CronJob controller in kube-controller-manager is behind or down.",
                        "Check kube-controller-manager's health and the CronJob's events.",
                        f"kubectl -n {namespace(c)} describe cronjob {name(c)}",
                        [
                            f"lastScheduleTime {st.get('lastScheduleTime') or 'never'}",
                            f"schedule {sp['schedule']}, {plural(missed, 'run')} due since",
                        ],
                        due,
                        namespaces=[namespace(c)],
                    ),
                )
            )
    return rollup(hits, "CronJobs")


@check("jobs", needs=("cronjobs",), rank=70)
def cronjob_suspended_long(snap: Snapshot):
    """CronJobs suspended for a long time: worth knowing, nothing more."""
    hits = []
    for c in snap.get("cronjobs"):
        if not spec(c).get("suspend"):
            continue
        last = ts(status(c).get("lastScheduleTime"))
        base = last or when(c)
        if not base or snap.now - base < 7 * 86400:
            continue
        days = int((snap.now - base) // 86400)
        r = f"{namespace(c)}/cronjob/{name(c)}"
        hits.append(
            (
                "long",
                "are suspended and have not run for a long time",
                Finding(
                    "cronjob_suspended_long",
                    "jobs",
                    "notice",
                    r,
                    f"CronJob {namespace(c)}/{name(c)} is suspended and "
                    + (f"last ran at least {days} days ago" if last else f"has never run in its {days} days"),
                    "Someone set suspend: true and it was never turned back on.",
                    "Resume it if it should run, or delete it if it is no longer needed.",
                    f"kubectl -n {namespace(c)} get cronjob {name(c)}",
                    [f"lastScheduleTime {status(c).get('lastScheduleTime') or 'never'}"],
                    base,
                    namespaces=[namespace(c)],
                ),
            )
        )
    return rollup(hits, "CronJobs", limit=2)


@check("jobs", needs=("cronjobs", "jobs"), rank=70)
def cronjob_piling_up(snap: Snapshot):
    """CronJobs with concurrencyPolicy Allow that have several runs going at once because they do not finish."""
    ix, owned, hits = Ix(snap), _cron_jobs(snap), []
    for c in snap.get("cronjobs"):
        if (spec(c).get("concurrencyPolicy") or "Allow") != "Allow":
            continue
        running = [
            jb for jb in owned.get((namespace(c), name(c)), []) if not job_done(jb) and not spec(jb).get("suspend")
        ]
        if len(running) < 3:
            continue
        running.sort(key=lambda jb: ts(status(jb).get("startTime")) or when(jb) or snap.now)
        oldest = running[0]
        causes = [(f[0], f[1], name(p)) for jb in running[:3] for p in _pods_of(ix, jb) if (f := job_pod_cause(ix, p))]
        kind, details, example = dominant(causes) if causes else (None, [], "")
        hours = int((snap.now - (ts(status(oldest).get("startTime")) or when(oldest) or snap.now)) // 3600)
        r = f"{namespace(c)}/cronjob/{name(c)}"
        hits.append(
            (
                "pile",
                "have runs piling up",
                Finding(
                    "cronjob_piling_up",
                    "jobs",
                    "broken" if len(running) >= 10 else "at_risk",
                    r,
                    f"CronJob {namespace(c)}/{name(c)} has {len(running)} runs active at once because "
                    f"concurrencyPolicy is Allow; "
                    f"the oldest started {hours} h ago",
                    (
                        f"The runs do not finish: {JOB_WHY[kind]}."
                        if kind in JOB_WHY
                        else "Each run takes longer than the interval between runs (or hangs), so new ones start on "
                        "top of old ones"
                    )
                    + ", and every extra run takes a node's resources.",
                    "Fix why the runs do not finish, and set concurrencyPolicy to Forbid (or Replace) so they stop "
                    "stacking.",
                    _job_command(kind, namespace(c), example) if example else f"kubectl -n {namespace(c)} get jobs",
                    ([f"{len(running)} unfinished runs, oldest {name(oldest)}"] + details)[:5],
                    ts(status(oldest).get("startTime")) or when(oldest),
                    affects=len(running),
                    namespaces=[namespace(c)],
                    covers={pod_ref(p) for jb in running for p in _pods_of(ix, jb)},
                ),
            )
        )
    return rollup(hits, "CronJobs")


@check("jobs", needs=("cronjobs", "jobs"), rank=70)
def cronjob_runs_failing(snap: Snapshot):
    """CronJobs whose most recent finished runs failed, with the pods' reason."""
    ix, owned, hits = Ix(snap), _cron_jobs(snap), []
    for c in snap.get("cronjobs"):
        if spec(c).get("suspend"):
            continue
        done = []
        for jb in owned.get((namespace(c), name(c)), []):
            state = job_done(jb)
            if state:
                done.append(
                    (
                        ts(condition(jb, "Failed" if state == "failed" else "Complete").get("lastTransitionTime"))
                        or when(jb)
                        or 0,
                        state,
                        jb,
                    )
                )
        done.sort(key=lambda t: t[0])
        streak = []
        for end, state, jb in reversed(done):
            if state != "failed":
                break
            streak.append((end, jb))
        if not streak or snap.now - streak[0][0] > 14 * 86400:
            continue
        success = ts(status(c).get("lastSuccessfulTime"))
        if success and success >= streak[0][0]:
            continue
        latest = streak[0][1]
        causes = [(f[0], f[1], name(p)) for p in _pods_of(ix, latest) if (f := job_pod_cause(ix, p))]
        kind, details, example = dominant(causes) if causes else (None, [], "")
        why = JOB_WHY.get(kind or "", "")
        n = len(streak)
        r = f"{namespace(c)}/cronjob/{name(c)}"
        reasons = Counter(condition(jb, "Failed").get("reason") or "Failed" for _, jb in streak)
        hits.append(
            (
                str(n >= 2),
                "have failing runs",
                Finding(
                    "cronjob_runs_failing",
                    "jobs",
                    "broken" if n >= 2 else "notice",
                    r,
                    f"CronJob {namespace(c)}/{name(c)}: the last {n} runs all failed"
                    if n >= 2
                    else f"CronJob {namespace(c)}/{name(c)}: the last run failed",
                    (
                        "Its latest runs ended in failure"
                        + (f" because {why}" if why else "")
                        + ", so the work it does is not being done."
                        if n >= 2
                        else "Its latest run failed"
                        + (f" because {why}" if why else "")
                        + "; the next scheduled run may succeed."
                    ),
                    "Read the failing pod's log and fix the cause; the CronJob needs no restart.",
                    _job_command(kind, namespace(c), example),
                    ([", ".join(f"{k} x{v}" for k, v in reasons.items())] + details)[:5],
                    streak[-1][0],
                    affects=n,
                    namespaces=[namespace(c)],
                    covers={pod_ref(p) for _, jb in streak for p in _pods_of(ix, jb)},
                ),
            )
        )
    return rollup(hits, "CronJobs")


# ── HorizontalPodAutoscalers ─────────────────────────────────────────────────


def _api_state(snap: Snapshot, api: str) -> tuple[str, bool | None]:
    """(a line about the APIService, whether it is available or None when unknown)."""
    svc = next((a for a in snap.get("apiservices") if name(a) == f"v1beta1.{api}"), None)
    if svc is None:
        return (f"no APIService v1beta1.{api}" if "apiservices" in snap.objects else ""), (
            False if "apiservices" in snap.objects else None
        )
    c = condition(svc, "Available")
    ok = c.get("status") == "True"
    return (
        f"APIService v1beta1.{api}: "
        + ("Available" if ok else f"Available=False {c.get('reason') or ''}: {cut(c.get('message'), 130)}")
    ), ok


@check("jobs", needs=("horizontalpodautoscalers",), rank=70)
def hpa_cannot_read_metrics(snap: Snapshot):
    """Autoscalers whose ScalingActive has been False for a while: they cannot read metrics, and why."""
    hits = []
    apis: dict[str, list[tuple[dict, str, str]]] = defaultdict(list)
    for h in snap.get("horizontalpodautoscalers"):
        able = condition(h, "AbleToScale")  # a missing target is reported here, not on ScalingActive
        able_since = ts(able.get("lastTransitionTime"))
        if (
            able.get("status") == "False"
            and able.get("reason") in ("FailedGetScale", "FailedUpdateScale")
            and able_since
            and snap.now - able_since >= 600
        ):
            target = (spec(h).get("scaleTargetRef") or {}).get("name") or "its target"
            gone = able.get("reason") == "FailedGetScale"
            hits.append(
                (
                    "target",
                    "cannot reach their target",
                    Finding(
                        "hpa_cannot_read_metrics",
                        "jobs",
                        "at_risk",
                        f"{namespace(h)}/horizontalpodautoscaler/{name(h)}",
                        f"HorizontalPodAutoscaler {namespace(h)}/{name(h)} "
                        + (f"cannot find what it scales ({target})" if gone else f"cannot resize {target}"),
                        "The autoscaler cannot read the scale of its target: it was deleted or renamed, or the name "
                        "or kind is wrong."
                        if gone
                        else "The autoscaler computes a size but the API refuses to apply it (often missing "
                        "permissions on the scale subresource).",
                        "Point scaleTargetRef at an existing workload, or delete the autoscaler."
                        if gone
                        else "Read the error and grant the permission or fix the target.",
                        f"kubectl -n {namespace(h)} describe hpa {name(h)}",
                        [cut(able.get("message"))],
                        able_since,
                        namespaces=[namespace(h)],
                    ),
                )
            )
            continue
        c = condition(h, "ScalingActive")
        since = ts(c.get("lastTransitionTime"))
        reason, msg = c.get("reason") or "", c.get("message") or ""
        if c.get("status") != "False" or reason == "ScalingDisabled" or not since or snap.now - since < 600:
            continue
        mx = spec(h).get("maxReplicas")
        at_max = bool(mx) and (status(h).get("currentReplicas") or 0) >= mx
        tail = (
            f" It sits at maxReplicas {mx} and, while it cannot read metrics, it cannot scale back down."
            if at_max
            else ""
        )
        r = f"{namespace(h)}/horizontalpodautoscaler/{name(h)}"
        target = (spec(h).get("scaleTargetRef") or {}).get("name") or "its target"
        if m := re.search(r"missing request for (\w+) in container (\S+) of Pod (\S+)", msg):
            hits.append(
                (
                    "requests",
                    "cannot scale: a container has no request",
                    Finding(
                        "hpa_cannot_read_metrics",
                        "jobs",
                        "at_risk",
                        r,
                        f"HorizontalPodAutoscaler {namespace(h)}/{name(h)} cannot scale: a container of {target} has "
                        f"no {m.group(1)} request",
                        f"Utilization is a percentage of the request, so container {m.group(2)} (pod {m.group(3)}) "
                        f"without a "
                        f"{m.group(1)} request makes the autoscaler give up on the whole target.{tail}",
                        f"Set resources.requests.{m.group(1)} on every container of {target}, sidecars included.",
                        f"kubectl -n {namespace(h)} get deployment {target} -o yaml",
                        [cut(msg)],
                        since,
                        namespaces=[namespace(h)],
                    ),
                )
            )
        else:
            api = "metrics.k8s.io"
            if re.search(r"custom\.metrics|reason \w*Pods?Metric|FailedGet(Pods|Object)Metric", msg + reason):
                api = "custom.metrics.k8s.io"
            elif re.search(r"external\.metrics|FailedGetExternalMetric", msg + reason):
                api = "external.metrics.k8s.io"
            elif not re.search(r"metrics|FailedGet", msg + reason):
                hits.append(
                    (
                        "other",
                        "cannot scale",
                        Finding(
                            "hpa_cannot_read_metrics",
                            "jobs",
                            "at_risk",
                            r,
                            f"HorizontalPodAutoscaler {namespace(h)}/{name(h)} cannot scale: "
                            f"{reason or 'ScalingActive is False'}",
                            f"The autoscaler reports it cannot compute a replica count.{tail}",
                            "Read the condition's message.",
                            f"kubectl -n {namespace(h)} describe hpa {name(h)}",
                            [cut(msg)],
                            since,
                            namespaces=[namespace(h)],
                        ),
                    )
                )
                continue
            apis[api].append((h, reason, msg))
    out = rollup(hits, "HorizontalPodAutoscalers")
    for api, items in apis.items():
        line, ok = _api_state(snap, api)
        servers = [p for p in snap.get("pods") if "metrics-server" in name(p)] if api == "metrics.k8s.io" else []
        sready = sum(1 for p in servers if condition(p, "Ready").get("status") == "True")
        at_max = [
            h
            for h, _, _ in items
            if spec(h).get("maxReplicas") and (status(h).get("currentReplicas") or 0) >= spec(h)["maxReplicas"]
        ]
        who = "metrics-server" if api == "metrics.k8s.io" else f"the {api.split('.')[0]} metrics adapter"
        if ok is False:
            cause = f"The metrics APIService is not available, so {who} is likely down or unreachable."
        elif ok:
            cause = (
                "The metrics API is available but returned no usable data for these workloads' pods (they may be "
                "not ready, just started, or the metric does not exist)."
            )
        else:
            cause = f"The autoscalers cannot get metrics from {who}."
        if at_max:
            cause += (
                f" {plural(len(at_max), 'autoscaler')} sit at maxReplicas and, while they cannot read metrics, cannot "
                "scale back down."
                if len(at_max) > 1
                else f" {name(at_max[0])} sits at maxReplicas {spec(at_max[0]).get('maxReplicas')} and, while it "
                f"cannot "
                "read metrics, it cannot scale back down."
            )
        first = items[0][0]
        since = min(ts(condition(h, "ScalingActive").get("lastTransitionTime")) or snap.now for h, _, _ in items)
        n = len(items)
        out.append(
            Finding(
                "hpa_cannot_read_metrics",
                "jobs",
                "at_risk",
                f"{namespace(first)}/horizontalpodautoscaler/{name(first)}",
                (
                    f"{n} HorizontalPodAutoscalers cannot read metrics: {who} is not delivering them"
                    if n > 1
                    else f"HorizontalPodAutoscaler {namespace(first)}/{name(first)} cannot read metrics: {who} is not "
                    f"delivering them"
                ),
                cause + " Until then they do not scale up under load.",
                (
                    "Check the metrics-server pods and the APIService; `kubectl top pods` fails the same way."
                    if api == "metrics.k8s.io"
                    else "Check the metrics adapter's pods and logs, and the metric name and selector in the "
                    "autoscaler."
                ),
                "kubectl get apiservice | grep metrics"
                if api == "metrics.k8s.io"
                else f"kubectl get apiservice v1beta1.{api}",
                ([line] if line else [])
                + ([f"metrics-server pods ready: {sready} of {len(servers)}"] if servers else [])
                + [f"{namespace(h)}/{name(h)}: {cut(msg, 110)}" for h, _, msg in items[:3]],
                since,
                affects=n,
                namespaces=sorted({namespace(h) for h, _, _ in items}),
            )
        )
    return out


@check("jobs", needs=("horizontalpodautoscalers",), rank=70)
def hpa_pinned_at_max(snap: Snapshot):
    """Autoscalers at maxReplicas that still want more, for at least 10 minutes."""
    hits = []
    for h in snap.get("horizontalpodautoscalers"):
        lim = condition(h, "ScalingLimited")
        since = ts(lim.get("lastTransitionTime"))
        mx = spec(h).get("maxReplicas")
        if (
            lim.get("status") != "True"
            or lim.get("reason") != "TooManyReplicas"
            or not mx
            or not since
            or snap.now - since < 600
            or (status(h).get("currentReplicas") or 0) < mx
            or condition(h, "ScalingActive").get("status") == "False"
        ):
            continue
        targets = {
            ((m.get("resource") or {}).get("name")): ((m.get("resource") or {}).get("target") or {}).get(
                "averageUtilization"
            )
            for m in spec(h).get("metrics") or []
        }
        facts = []
        for m in status(h).get("currentMetrics") or []:
            res = m.get("resource") or {}
            cur = (res.get("current") or {}).get("averageUtilization")
            if cur is not None:
                facts.append(f"{res.get('name')} at {cur}% of request, target {targets.get(res.get('name'))}%")
        r = f"{namespace(h)}/horizontalpodautoscaler/{name(h)}"
        hits.append(
            (
                "max",
                "are at their maximum and still want more",
                Finding(
                    "hpa_pinned_at_max",
                    "jobs",
                    "at_risk",
                    r,
                    f"HorizontalPodAutoscaler {namespace(h)}/{name(h)} is at its maximum of {mx} replicas and still "
                    f"wants more",
                    "The load is above what the maximum number of replicas can carry, so requests may be slow or "
                    "failing, "
                    "or it is being held there by a metric that never comes down.",
                    "Raise maxReplicas if there is room for more pods, or find what is using the capacity (a loop, a "
                    "slow "
                    "dependency, a bad release).",
                    f"kubectl -n {namespace(h)} describe hpa {name(h)}",
                    facts[:3] + [f"limited since {lim.get('lastTransitionTime')}"],
                    since,
                    namespaces=[namespace(h)],
                ),
            )
        )
    return rollup(hits, "HorizontalPodAutoscalers")
