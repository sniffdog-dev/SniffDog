"""What an agent can look at through Sniffdog, read-only: the same answers for the built-in chat and for MCP clients.

Each function is one question an on-call engineer asks (what died, what changed, can this workload's fix be tested,
what is the proof) answered as plain data from the cluster, Prometheus and this machine's records. They are
synchronous (callers run them in a worker thread) and raise on failure; callers turn that into a sentence.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import Counter

MAX_HOURS = 14 * 24
_metrics_lock = threading.Lock()  # Metrics keeps one event loop: two tool calls must not drive it at once


def _window(hours: float) -> float:
    return max(0.25, min(float(hours), MAX_HOURS)) * 3600


MOST = 20  # an answer with a hundred and fifty workloads is one that nobody reads to its end, and it fills an agent's memory


def _the_rest(items: list[dict], shown: int, how: str) -> dict:
    """What a long answer leaves out, counted: so that "20 workloads died" is never said when it was 151."""
    left = items[shown:]
    if not left:
        return {}
    spaces = Counter(str(i.get("ref") or "").split("/")[0] for i in left)
    causes = Counter(str(i["cause"]) for i in left if i.get("cause"))
    return {"not_shown": {"workloads": len(left), "by_namespace": dict(spaces.most_common(8)), **({"by_cause": dict(causes.most_common(6))} if causes else {}),
                          "how_to_see_them": how}}


def what_died(hours: float = 24, namespace: str = "") -> dict:
    from backend.harness.casualties import telling_line

    from . import kit
    from .brief_cli import collect

    b, _ = collect(kit.kube(quiet=True), _window(hours), [namespace] if namespace else None)
    keep = ("ref", "headline", "still_dying", "dying_now", "deaths", "lower_bound", "first", "last", "change",
            "memory", "recurrence", "next_step", "next_note", "message")
    return {"headline": b["window"]["words"], "casualties": [
        {**{k: c.get(k) for k in keep}, "last_words": telling_line(c.get("last_words") or [])}
        for c in b["casualties"][:MOST]], **_the_rest(b["casualties"], MOST, "what_died with one of these namespaces"),
        "also_noticed": b["also_noticed"][:MOST], "totals": b["totals"],
        "heading_for_trouble": [{k: h.get(k) for k in ("ref", "kind", "limit", "unit", "now", "at", "earliest",
                                                       "latest", "slope_per_hour", "since", "next_step")}
                                for h in (b.get("heading") or [])[:MOST]],
        "missing": b["missing"]}


def can_i_leave(until: str = "") -> dict:
    """Can the person log off, and what happens before they are back? The answer of `sniffdog bye`, as data."""
    from . import kit, leaving
    from .brief_cli import collect

    now = time.time()
    back = leaving.back_at(now, until)
    b, g = collect(kit.kube(quiet=True), 86400.0, None, now=now, cluster=True)
    a = leaving.answer(b, g.evidence, now, back)
    keep, few = ("title", "why", "next", "command"), MOST // 2
    more = {k: len(a[k]) - few for k in ("fresh", "again", "meanwhile", "known", "stay") if len(a[k]) > few}
    return {**{k: a[k] if isinstance(a[k], str) else a[k][:few] for k in ("answer", "sentence", "back", "fresh", "again", "meanwhile", "known")},
            "will_not_wait": [{k: t.get(k) for k in keep} for t in a["stay"][:few]], "not_known": a["unseen"],
            **({"not_shown": {{"stay": "will_not_wait"}.get(k, k): n for k, n in more.items()}} if more else {})}


def check_cluster(area: str = "", namespace: str = "", limit: int = 0) -> dict:
    from backend.harness.checks.base import AREAS
    from backend.harness.undo import default_namespace

    from . import kit
    from .brief_cli import _prometheus
    from .checkup import check

    if area and area not in AREAS:
        raise ValueError(f"no area {area!r}: use one of {', '.join(AREAS)}, or none for all")
    clients = kit.kube(quiet=True)
    found = check(clients, _prometheus(clients), namespaces=[namespace] if namespace else None,
                  names=[default_namespace(clients.context)]).to_dict()
    if area:
        found["findings"] = [f for f in found["findings"] if f["area"] == area]
        found["checked"] = {k: n for k, n in found["checked"].items() if k == area}
        found["not_checked"] = [n for n in found["not_checked"] if n["area"] == area]
    return cluster_report(found, limit)


def cluster_report(report: dict, limit: int = 0) -> dict:
    """The cluster checks for an agent: what could not be checked first, then whole findings, as many as fit in
    ``limit`` characters (0: all). Cut-off JSON would lose exactly what keeps the agent from calling unknown fine."""
    import json

    from backend.harness.checks.base import AREAS

    unknown: dict[str, list[str]] = {}
    for n in report["not_checked"]:
        whys = unknown.setdefault(AREAS[n["area"]], [])
        if n["why"] not in whys:
            whys.append(n["why"])
    out = {"checked": report["checked"], "not_checked": unknown, "findings": [], "more_findings": 0}
    every = [{k: v for k, v in f.items() if k != "covers" and v not in (None, "", [], 0)} for f in report["findings"]]
    for i, f in enumerate(every):
        out["findings"].append(f)
        out["more_findings"] = len(every) - i - 1
        if limit and len(json.dumps(out, indent=1, default=str)) > limit:
            out["findings"].pop()
            out["more_findings"] = len(every) - i
            break
    return out


def what_changed(hours: float = 12, namespace: str = "") -> list[dict]:
    from .timeline_cli import found

    rows, note = found(time.time() - _window(hours), [namespace] if namespace else None, cluster=True)
    return [*rows, {"note": note}] if note else rows


def _containers(workload: dict) -> list[dict]:
    """Each container's image, resources and env names, at a glance (the settings themselves are in ``details``)."""
    return [{"name": c.get("name"), "image": c.get("image"),
             **{part: dict((c.get("resources") or {}).get(part) or {}) for part in ("limits", "requests")},
             "env_names": [e.get("name") for e in c.get("env") or []]}
            for c in workload["spec"]["template"]["spec"].get("containers") or []]


def _named(k, namespace: str, name: str) -> tuple[str, object]:
    """(the workload as it is written down, the object). A bare name is a Deployment's; where there is none, the
    StatefulSet or DaemonSet that is called so."""
    from backend.harness import kinds

    asked = [name] if "/" in name else [kinds.target(kind, name) for kind in kinds.KINDS]
    missing = None
    for target in asked:
        kind, plain = kinds.split(target)
        try:
            return target, getattr(k.apps, kinds.READ[kind])(plain, namespace)
        except Exception as exc:  # noqa: BLE001 - only "there is none" goes on to the next kind
            if getattr(exc, "status", None) != 404:
                raise
            missing = missing or exc
    raise missing


def _tried(ex, namespace: str, target: str, blockers: list[str]) -> str:
    """Where a fix for this workload is tried first, in one sentence."""
    from backend.harness import kinds
    from backend.harness.parts import NoPart, WontStick

    if not blockers:
        return "on a copy next to an unchanged copy, on live traffic"
    try:
        part = asyncio.run(ex.plan_part(namespace, target, 1))
    except WontStick as exc:
        return f"nowhere: {exc}"
    except NoPart as exc:
        return f"on the whole {kinds.noun(target)}, checked before and after and undone if it does not help ({exc})"
    few = "one" if part.of < 6 else "some"
    return (f"on {few} of its own {part.of} pods first, next to others that restart unchanged; the person who approves it is told "
            "which, and it goes back if it does not help")


def _details(k, dep, namespace: str, kind: str = "deployment") -> dict:
    """What can break the workload, with credentials masked: settings, command lines, probes, scheduling, strategy,
    Services and their endpoints, the ConfigMaps it reads, and its revision history."""
    from backend.harness import views

    from backend.harness import kinds

    from .cluster import ClusterReader

    reader = ClusterReader(core=k.core, apps=k.apps, prometheus_url="", networking=k.net,
                           discovery=k.discovery or False)
    as_json = views.as_dict(dep)
    seen = views.deployment_view(kinds.like_deployment(kind, as_json))
    keep = ("name", "command", "args", "env", "env_from", "ports", "readiness_probe", "liveness_probe",
            "startup_probe", "volume_mounts")
    return {
        "containers": [{key: c[key] for key in keep if key in c} for c in seen["containers"]],
        **{key: seen[key] for key in ("init_containers", "scheduling", "strategy", "volumes", "storage", "pod_labels")
           if key in seen},
        **reader.around(as_json, namespace, config_values=True, kind=kind),
    }


def _levels(metrics, entity: str, now: float) -> dict:
    """Every named metric that has data: its level now and an hour ago."""
    out = {}
    with _metrics_lock:
        for name in sorted(metrics.endpoint.source()._queries):
            query = metrics.query_for(entity, name)
            level = metrics.read(entity, name)
            if query is None or level is None:
                continue
            before = metrics.query(query, at=now - 3600)
            then = None
            if len(before) == 1:
                then = float(before[0]["value"][1])
                then = then if then == then and abs(then) != float("inf") else None
            out[name] = {"now": round(level, 3), "hour_ago": None if then is None else round(then, 3)}
    return out


def _app_metrics(metrics, entity: str, levels: dict) -> tuple[dict, dict]:
    """(under which names this app's requests are counted, why a metric about them has no data and what to do about it)."""
    from backend.harness.families import METRICS

    if not hasattr(metrics, "read_from"):
        return {}, {}
    with _metrics_lock:
        counted = {m: r["from"] for m, r in metrics.read_from(entity, [m for m in METRICS if m in levels]).items()}
        silent = {m: f"{why[0]}. {why[1]}." for m in ("error_rate", "p99_latency") if m not in levels and (why := metrics.lacks(entity, m))}
    return counted, silent


def workload(namespace: str, deployment: str) -> dict:
    """One workload before a fix: its settings, how it is doing, how a fix would be tested and on which metrics, and
    what was already tried."""
    from backend.harness import kinds, views
    from backend.harness.health import dies_too_seldom
    from backend.harness.prometheus import k8s_entity_id, news, why_none

    from . import guard_context, kit

    k, now = kit.kube(quiet=True), time.time()
    deployment, dep = _named(k, namespace, deployment)
    kind = kinds.split(deployment)[0]
    ex = kit.executor(k)
    blockers = asyncio.run(ex.clone_blockers(namespace, deployment))
    metrics = kit.metrics(k)
    entity = k8s_entity_id(namespace, deployment)
    levels = _levels(metrics, entity, now) if metrics is not None else {}
    counted, silent = _app_metrics(metrics, entity, levels) if metrics is not None else ({}, {})
    health = asyncio.run(ex.health(namespace, deployment))
    failing, seldom = health.problems if health is not None else [], dies_too_seldom(health)
    why_not = list(blockers)
    # what Kubernetes itself shows as broken can be judged without any metric
    if metrics is None and not failing:
        why_not.append(" ".join(why_none()))
    elif not levels and not failing:
        why = metrics.lacks(entity, "memory_usage")
        why_not.append(f"{why[0]}. {why[1]}." if why else "Prometheus has no data for this workload, so a fix could not be measured")
    counts = kinds.like_deployment(kind, views.as_dict(dep))
    return {
        **({"tell_the_person": said} if (said := news()) else {}),
        "workload": f"{namespace}/{deployment}", "cluster": k.context,
        "replicas": {"wanted": counts["spec"].get("replicas"), "ready": (counts.get("status") or {}).get("readyReplicas") or 0},
        "containers": _containers(views.as_dict(dep)),
        "details": _details(k, dep, namespace, kind),
        "metrics": levels,
        "metrics_note": "memory_usage, cpu_usage: % of the limit; error_rate, cpu_throttled_pct: %; p99_latency: ms; "
                        "memory_working_set: MiB; restart_count: in the last 10 minutes",
        **({"metrics_from": counted} if counted else {}), **({"metrics_without_data": silent} if silent else {}),
        "fix_can_be_tested_on_a_copy": not why_not, "why_not": why_not,
        "a_fix_is_tried": _tried(ex, namespace, deployment, blockers),
        "can_claim": sorted([*(m for m in levels if m != "restart_count" or not seldom), *(["health"] if failing else [])]),
        **({"not_restart_count": seldom} if seldom and "restart_count" in levels else {}),
        "health": "could not be read" if health is None else failing or "nothing wrong in Kubernetes",
        "already_tried": guard_context.fixes_for(namespace, deployment),
        "undo_timers": guard_context.timers(namespace, deployment),
    }


# ── the proof, for a pull request or a change ticket ──────────────────────────

TITLES = {"confirmed": "proven", "refuted": "not proven", "aborted": "made things worse",
           "inconclusive": "couldn't tell", "failed_to_apply": "couldn't tell"}


def _prediction(e: dict) -> str:
    if e.get("metric") == "health":
        return f"the workload is healthy in Kubernetes within {e['within_seconds']:g} seconds"
    words = {"drop_pct": "falls by at least {}%", "rise_pct": "rises by at least {}%", "lt": "is below {}",
             "le": "is at most {}", "gt": "is above {}", "ge": "is at least {}"}
    return (f"{str(e['metric']).replace('_', ' ')} " + words[e["comparator"]].format(f"{e['value']:g}")
            + f" within {e['within_seconds']:g} seconds")


def proof(view: dict, receipt: dict, signed_by: str = "") -> str:
    """A finished test as Markdown to paste into a pull request: what was changed, what was predicted before the
    test, what was measured, and the limits. A simulated run says so in its title."""
    from . import names
    from .guard_context import change_words

    simulated = view.get("evidence") == "simulated"
    controlled = view.get("evidence") == "causal"
    title = "weak proof" if view.get("words") == "weak proof" else TITLES[view["outcome"]]
    part = view.get("part")
    if part:
        title = f"{'improved' if view.get('words') == 'improved' else title} on {part['size']} of {part['of']} pods"
    elif view.get("tested_on_copy") is False:
        title = {"confirmed": "improved, not tested on a copy",
                 "refuted": "did not improve, not tested on a copy"}.get(view["outcome"], title)
    title += " (simulated run: nothing real was tested)" if simulated else ""
    how = (f"{part['size']} of the {part['of']} pods of the workload itself, next to {part['beside']} that were restarted unchanged" if part
           else "a copy with the fix next to an unchanged copy, both taking a share of the same live traffic" if controlled
           else "a simulated cluster, for a demo" if simulated
           else f"before and after the change, on the {view.get('noun') or 'deployment'} itself")
    lines = [f"### Sniffdog test: {title}", "", view["sentence"], "", "| | |", "|---|---|",
             f"| Workload | `{names.where(receipt['incident'].get('namespace'), receipt['incident'].get('workload'))}` |",
             f"| Change | {change_words(receipt['fix']).replace('|', '/')} |",
             f"| Predicted before the test | {'; '.join(_prediction(e) for e in receipt['fix']['expectations'])} |",
             f"| How it was tested | {how} |"]
    if view.get("effect_pct") is not None:
        band = view.get("ci_pct")
        # the effect is counted in the predicted direction: 30% means it improved by 30%, below zero that it got worse
        lines.append(f"| Measured improvement in {view['metric'].replace('_', ' ')} | {view['effect_pct'] + 0.0:g}%"
                     + (f" (95% interval {band[0] + 0.0:g}% to {band[1] + 0.0:g}%)" if band else "") + " |")
    rails = view.get("guardrails") or {}
    if rails.get("checked"):
        lines.append(f"| Would have stopped the test | a clear rise in {', '.join(rails['checked']).replace('_', ' ')} |")
    if rails.get("unchecked"):
        lines.append(f"| **Not checked** (no data) | {', '.join(rails['unchecked']).replace('_', ' ')} |")
    lines.append(f"| Submitted by / test approved by | {view['agent']} / "
                 f"{receipt['decision'].get('approved_by') or '-'} |")
    if signed_by:
        lines.append(f"| Signed off by (second person) | {signed_by} |")
    seal = receipt.get("integrity") or {}
    lines += ["", f"Receipt `{receipt['contract_id']}`"
              + (f", sha256 `{seal['content_sha256']}`" if seal.get("content_sha256") else " (draft)")
              + ". Tested with [Sniffdog](https://sniffdog.dev)."]
    return "\n".join(lines) + "\n"
