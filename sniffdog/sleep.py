"""Sleep thieves: problems ranked by the nights they ruin, not by severity.

A dashboard ranks by error count; the person on call ranks by "what woke me up". For each night (22:00 to 07:00, local) this
looks at which workloads went down, and answers the question that gets work prioritised: *which one thing, if it had been
fixed, would have given back the most quiet nights?* A night counts as given back only if nothing else went down in it, so the
number is what would really have changed.

It reads restarts from Prometheus when there is one (weeks of history) and the recorder's deaths otherwise.
"""

from __future__ import annotations

import datetime as dt
import time

FROM, TO = 22, 7  # the night, local hours


def night_of(t: float) -> str | None:
    """The date of the evening a moment's night began on, or None in the daytime."""
    d = dt.datetime.fromtimestamp(t)
    if d.hour >= FROM:
        return d.date().isoformat()
    if d.hour < TO:
        return (d.date() - dt.timedelta(days=1)).isoformat()
    return None


def rank(deaths: list[tuple[float, str, float]], nights_seen: int) -> dict:
    """[(when, workload, how many)] → the thieves. Nights given back are worked out one fix after another: the second
    number assumes the first thing is fixed too."""
    nights: dict[str, dict[str, float]] = {}
    for at, ref, n in deaths:
        night = night_of(at)
        if night:
            nights.setdefault(night, {})
            nights[night][ref] = nights[night].get(ref, 0) + n
    thieves: dict[str, dict] = {}
    for night, who in nights.items():
        for ref, n in who.items():
            t = thieves.setdefault(ref, {"workload": ref, "nights": 0, "times": 0.0, "last_night": ""})
            t["nights"] += 1
            t["times"] += n
            t["last_night"] = max(t["last_night"], night)
    left, order = {k: set(v) for k, v in nights.items()}, []
    while left and len(order) < 5:
        alone = {ref: sum(1 for who in left.values() if who == {ref}) for who in left.values() for ref in who}
        best = max(alone, key=lambda r: (alone[r], thieves[r]["nights"], thieves[r]["times"], r))
        order.append({"fix": best, "quiet_nights_given_back": alone[best]})
        left = {k: v - {best} for k, v in left.items() if v - {best}}
    rows = sorted(thieves.values(), key=lambda t: (-t["nights"], -t["times"]))
    for r in rows:
        r["times"] = int(round(r["times"]))
    return {"nights": nights_seen, "bad_nights": len(nights), "thieves": rows[:8], "fix_in_this_order": order}


def sentence(r: dict) -> str:
    n, bad = r["nights"], r["bad_nights"]
    if not bad:
        return f"Nothing went down at night in the last {n} nights. Somebody is doing something right."
    first = r["fix_in_this_order"][0]
    said = f"{bad} of the last {n} nights were disturbed."
    if first["quiet_nights_given_back"]:
        back = first["quiet_nights_given_back"]
        return f"{said} Fix {first['fix']} and {back} of them would have been quiet."
    two = r["fix_in_this_order"][:2]
    if len(two) == 2 and two[1]["quiet_nights_given_back"]:
        return (f"{said} No single fix gives one back: {two[0]['fix']} and {two[1]['fix']} went down together. Fixing both gives back "
                f"{two[1]['quiet_nights_given_back']}.")
    return f"{said} {first['fix']} was there most often, but never alone."


def report(days: int = 14, namespace: str = "") -> dict:
    """The last nights of the cluster this machine points at."""
    from backend.harness import casualties as C

    from . import guard_context, kit, presence

    days = max(1, min(int(days), 60))
    now = time.time()
    start = now - days * 86400
    deaths: list[tuple[float, str, float]] = []
    source, seen = "", days
    k = kit.kube(quiet=True)
    metrics = kit.metrics(k)
    if metrics is not None:
        step = 1800.0
        end = now - now % step
        sel = f'{{namespace="{namespace}"}}' if namespace else ""
        rows = metrics.range_all("sum by (namespace, pod) (increase(kube_pod_container_status_restarts_total"
                                 f"{sel}[30m])) > 0.5", end - days * 86400, end, step)
        probe = metrics.range_all("count(kube_pod_container_status_restarts_total)", end - days * 86400, end, step)
        if probe:
            source = f"restarts in Prometheus ({metrics.label})"
            have = [i for i, v in enumerate(probe[0][1]) if v is not None]
            seen = max(1, round((len(probe[0][1]) - have[0]) * step / 86400)) if have else days  # it may not go back that far
            for labels, vals in rows:
                ns = labels.get("namespace", "")
                if C.is_system(ns):
                    continue
                ref = f"{ns}/{C.workload_of_pod_name(labels.get('pod', ''))}"
                deaths += [(end - days * 86400 + i * step - step / 2, ref, v) for i, v in enumerate(vals) if v]
    if not source:
        recorded = guard_context._rows(presence._blackbox(), "SELECT namespace, workload, pod, COALESCE(finished, recorded) AS at "
                                       "FROM deaths WHERE COALESCE(finished, recorded) >= ?", (start,))
        meta = {r["key"]: guard_context._json(r["value"], 0.0) for r in guard_context._rows(
            presence._blackbox(), "SELECT key, value FROM meta WHERE key='started'")}
        if not recorded and not meta:
            raise ValueError("there is no history to read: no Prometheus was found, and the recorder has not run (`sniffdog brief --live`)")
        source = "deaths the recorder saw"
        seen = max(1, min(days, round((now - meta["started"]) / 86400))) if meta.get("started") else days
        deaths = [(r["at"], f"{r['namespace']}/{r['workload'] or presence.workload_name(r['pod'])}", 1.0) for r in recorded
                  if not namespace or r["namespace"] == namespace]
    r = rank(deaths, seen)
    mine = [s for s in guard_context._read("nights.json").get("sittings") or [] if isinstance(s, dict) and s.get("from", 0) >= start]
    return {"sentence": sentence(r), **r, "night": f"{FROM}:00 to {TO:02d}:00", "read_from": source,
            "you_were_up": {"nights": len({night_of(s["from"]) for s in mine}),
                            "minutes": round(sum(max(60.0, s["to"] - s["from"]) for s in mine) / 60)} if mine else None,
            "note": "A night is given back only if nothing else went down in it. What went down is known; who it woke is not."}
