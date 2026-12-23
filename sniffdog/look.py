"""What an agent can look at through Sniffdog, read-only: the same answers for the built-in chat and for MCP clients.

Each function is one question an on-call engineer asks (what died, what changed, can this workload's fix be tested,
what is the proof) answered as plain data from the cluster, Prometheus and this machine's records. They are
synchronous (callers run them in a worker thread) and raise on failure; callers turn that into a sentence.
"""

from __future__ import annotations

import asyncio
import threading
import time

MAX_HOURS = 14 * 24
_metrics_lock = threading.Lock()  # Metrics keeps one event loop: two tool calls must not drive it at once


def _window(hours: float) -> float:
    return max(0.25, min(float(hours), MAX_HOURS)) * 3600


def what_died(hours: float = 24, namespace: str = "") -> dict:
    from backend.harness.casualties import telling_line

    from . import kit
    from .brief_cli import collect

    b, _ = collect(kit.kube(quiet=True), _window(hours), [namespace] if namespace else None)
    keep = ("ref", "headline", "still_dying", "dying_now", "deaths", "lower_bound", "first", "last", "change",
            "memory", "recurrence", "next_step", "next_note", "message")
    return {"headline": b["window"]["words"], "casualties": [
        {**{k: c.get(k) for k in keep}, "last_words": telling_line(c.get("last_words") or [])}
        for c in b["casualties"]], "also_noticed": b["also_noticed"], "totals": b["totals"],
        "heading_for_trouble": [{k: h.get(k) for k in ("ref", "kind", "limit", "unit", "now", "at", "earliest",
                                                       "latest", "slope_per_hour", "since", "next_step")}
                                for h in b.get("heading") or []],
        "missing": b["missing"]}


def can_i_leave(until: str = "") -> dict:
    """Can the person log off, and what happens before they are back? The answer of `sniffdog bye`, as data."""
    from . import kit, leaving
    from .brief_cli import collect

    now = time.time()
    back = leaving.back_at(now, until)
    b, g = collect(kit.kube(quiet=True), 86400.0, None, now=now, cluster=True)
    a = leaving.answer(b, g.evidence, now, back)
    keep = ("title", "why", "next", "command")
    return {**{k: a[k] for k in ("answer", "sentence", "back", "fresh", "again", "meanwhile", "known")},
            "will_not_wait": [{k: t.get(k) for k in keep} for t in a["stay"]], "not_known": a["unseen"]}


def check_cluster(area: str = "", namespace: str = "", limit: int = 0) -> dict:
    from backend.harness.checks.base import AREAS

    from . import kit
    from .brief_cli import _prometheus
    from .checkup import check

    if area and area not in AREAS:
        raise ValueError(f"no area {area!r}: use one of {', '.join(AREAS)}, or none for all")
    clients = kit.kube(quiet=True)
    found = check(clients, _prometheus(clients), namespaces=[namespace] if namespace else None).to_dict()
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

    rows, note = found(time.time() - _window(hours), [namespace] if namespace else None)
    return [*rows, {"note": note}] if note else rows


def _containers(deployment) -> list[dict]:
    """Each container's image, resources and env names, at a glance (the settings themselves are in ``details``)."""
    out = []
    for c in deployment.spec.template.spec.containers:
        res = c.resources
        out.append({"name": c.name, "image": c.image,
                    "limits": dict((res.limits if res else None) or {}),
                    "requests": dict((res.requests if res else None) or {}),
                    "env_names": [e.name for e in c.env or []]})
    return out


def _details(k, dep, namespace: str) -> dict:
    """What can break the workload, with credentials masked: settings, command lines, probes, scheduling, strategy,
    Services and their endpoints, the ConfigMaps it reads, and its revision history."""
    from backend.harness import views

    from .cluster import ClusterReader

    reader = ClusterReader(core=k.core, apps=k.apps, prometheus_url="", networking=k.net,
                           discovery=k.discovery or False)
    as_json = views.as_dict(dep)
    seen = views.deployment_view(as_json)
    keep = ("name", "command", "args", "env", "env_from", "ports", "readiness_probe", "liveness_probe",
            "startup_probe", "volume_mounts")
    return {
        "containers": [{key: c[key] for key in keep if key in c} for c in seen["containers"]],
        **{key: seen[key] for key in ("init_containers", "scheduling", "strategy", "volumes", "pod_labels")
           if key in seen},
        **reader.around(as_json, namespace, config_values=True),
    }


def _levels(metrics, entity: str, now: float) -> dict:
    """Every named metric that has data: its level now and an hour ago."""
    out = {}
    with _metrics_lock:
        source = metrics.endpoint.source()
        for name in sorted(source._queries):
            query = source.query_for(entity, name)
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


def workload(namespace: str, deployment: str) -> dict:
    """One Deployment before a fix: its settings, how it is doing, whether a fix can be tested on a copy and on
    which metrics, and what was already tried."""
    from backend.harness.executors import K8sDeploymentExecutor
    from backend.harness.prometheus import k8s_entity_id

    from . import guard_context, kit

    k, now = kit.kube(quiet=True), time.time()
    dep = k.apps.read_namespaced_deployment(deployment, namespace)
    blockers = asyncio.run(K8sDeploymentExecutor(k.apps, k.core).clone_blockers(namespace, deployment))
    metrics = kit.metrics(k)
    levels = _levels(metrics, k8s_entity_id(namespace, deployment), now) if metrics is not None else {}
    health = asyncio.run(K8sDeploymentExecutor(k.apps, k.core, discovery_v1=k.discovery).health(namespace, deployment))
    failing = health.problems if health is not None else []
    why_not = list(blockers)
    # what Kubernetes itself shows as broken can be judged without any metric
    if metrics is None and not failing:
        why_not.append("no Prometheus was found, so a fix could not be measured")
    elif not levels and not failing:
        why_not.append("Prometheus has no data for this workload, so a fix could not be measured")
    status = dep.status
    return {
        "workload": f"{namespace}/{deployment}", "cluster": k.context,
        "replicas": {"wanted": dep.spec.replicas, "ready": (status.ready_replicas if status else 0) or 0},
        "containers": _containers(dep),
        "details": _details(k, dep, namespace),
        "metrics": levels,
        "metrics_note": "memory_usage, cpu_usage: % of the limit; error_rate, cpu_throttled_pct: %; p99_latency: ms; "
                        "memory_working_set: MiB; restart_count: in the last 10 minutes",
        "fix_can_be_tested_on_a_copy": not why_not, "why_not": why_not,
        "can_claim": sorted([*levels, *(["health"] if failing else [])]),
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
    from .guard_context import change_words

    simulated = view.get("evidence") == "simulated"
    controlled = view.get("evidence") == "causal"
    title = "weak proof" if view.get("words") == "weak proof" else TITLES[view["outcome"]]
    if view.get("tested_on_copy") is False:
        title = {"confirmed": "improved, not tested on a copy",
                 "refuted": "did not improve, not tested on a copy"}.get(view["outcome"], title)
    title += " (simulated run: nothing real was tested)" if simulated else ""
    how = ("a copy with the fix next to an unchanged copy, both taking a share of the same live traffic" if controlled
           else "a simulated cluster, for a demo" if simulated
           else "before and after the change, on the deployment itself")
    lines = [f"### Sniffdog test: {title}", "", view["sentence"], "", "| | |", "|---|---|",
             f"| Workload | `{receipt['incident'].get('namespace')}/{receipt['incident'].get('workload')}` |",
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
