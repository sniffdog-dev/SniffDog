"""Control plane: admission webhooks, aggregated APIs, API server and etcd health, control-plane pods, stuck namespaces,
event storms.

Left out on purpose: "this API server version is out of support". It needs to know the newest Kubernetes release, which
means a hard-coded date or a network call, and a table that goes stale would one day call a healthy cluster old. What
the snapshot can say without a calendar, version skew between the API server and its kubelets, is the nodes area's
``node_version_skew``.

When the API server or etcd is down there is nothing to read: these checks work from what it answered.
"""

from __future__ import annotations

import re

from ..casualties import ts
from .base import (
    Finding,
    Snapshot,
    check,
    condition,
    event_time,
    events_about,
    meta,
    name,
    namespace,
    ready,
    samples,
    selects,
    spec,
    status,
)

AREA = "control_plane"
NEW = 300  # seconds: a new object gets this long before it counts as stuck
DAY = 86400

WEBHOOK_KINDS = (
    ("validatingwebhookconfigurations", "validatingwebhookconfiguration"),
    ("mutatingwebhookconfigurations", "mutatingwebhookconfiguration"),
)
# the API group each built-in resource lives in: a rule on "pods" in group "apps" is not a rule on Pods
BUILTIN_GROUP = {
    "pods": "", "configmaps": "", "services": "", "serviceaccounts": "", "endpoints": "", "secrets": "",
    "namespaces": "", "nodes": "", "persistentvolumeclaims": "",
    "leases": "coordination.k8s.io", "endpointslices": "discovery.k8s.io",
    "deployments": "apps", "replicasets": "apps", "daemonsets": "apps", "statefulsets": "apps", "jobs": "batch",
}  # fmt: skip
# what kube-system and the controllers depend on writing: a webhook on these in kube-system can stall recovery
SYSTEM_RESOURCES = {"pods", "configmaps", "leases", "endpoints", "endpointslices", "services", "serviceaccounts",
                    "deployments", "replicasets", "daemonsets", "statefulsets", "secrets"}  # fmt: skip
BROAD_RESOURCES = SYSTEM_RESOURCES | {"jobs", "namespaces", "nodes", "persistentvolumeclaims"}
WRITE_OPS = ("CREATE", "UPDATE", "DELETE", "CONNECT")


def _cut(text, n: int = 200) -> str:
    """One line, at most n characters; the middle goes, because the reason is usually at the end of an error."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n * 11 // 20] + "…" + text[-(n - n * 11 // 20 - 1) :]


def _dur(seconds: float) -> str:
    return f"{seconds * 1000:.0f}ms" if seconds < 1 else f"{seconds:g}s"


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return (
        f"{seconds // DAY} days"
        if seconds >= 2 * DAY
        else f"{seconds // 3600} h" if seconds >= 7200 else f"{seconds // 60} min" if seconds >= 120 else f"{seconds} s"
    )


def _old_enough(snap: Snapshot, o: dict, at: float | None = None, window: float = NEW) -> bool:
    """False for an object (or a transition at ``at``) younger than ``window``. Unknown age counts as old."""
    born = at if at is not None else ts(meta(o).get("creationTimestamp"))
    return born is None or snap.now - born >= window


def _pct(v: float) -> str:
    return f"{v * 100:.0f}%" if v >= 0.1 else f"{v * 100:.1f}%"


def _ref(kind: str, o: dict) -> str:
    ns = namespace(o)
    return f"{kind}/{ns}/{name(o)}" if ns else f"{kind}/{name(o)}"


# ── admission webhooks ───────────────────────────────────────────────────────


def _namespace_labels(snap: Snapshot, *extra: str) -> dict[str, dict]:
    """Namespace -> labels. Namespaces always carry kubernetes.io/metadata.name; kube-system is assumed to exist."""
    out = {}
    for ns in snap.get("namespaces"):
        out[name(ns)] = {**(meta(ns).get("labels") or {}), "kubernetes.io/metadata.name": name(ns)}
    for n in ("kube-system", *extra):
        out.setdefault(n, {"kubernetes.io/metadata.name": n})
    return out


def _rule_sets(hook: dict) -> tuple[set[str], list[tuple[str, str]]]:
    """(operations, (apiGroup, resource) pairs) a webhook's rules ask for; "*" is expanded for operations."""
    ops: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for r in hook.get("rules") or []:
        for o in r.get("operations") or []:
            ops |= set(WRITE_OPS) if o == "*" else {o}
        for g in r.get("apiGroups") or ["*"]:
            for x in r.get("resources") or []:
                if x and (g, x) not in pairs:
                    pairs.append((g, x))
    return ops, pairs


def _everything(pairs) -> bool:
    return any(g == "*" and r in ("*", "*/*") for g, r in pairs)


def _hits(pairs, resource: str) -> bool:
    """Whether the rules include a built-in resource, in its real API group."""
    group = BUILTIN_GROUP.get(resource, "")
    return any(g in ("*", group) and r in ("*", "*/*", resource) for g, r in pairs)


def _describe(pairs) -> str:
    if _everything(pairs):
        return "all resources"
    whole = list(dict.fromkeys(g or "core" for g, r in pairs if r in ("*", "*/*")))
    named = [r if g in ("*", "") else f"{r}.{g}" for g, r in pairs if r not in ("*", "*/*")]
    named = list(dict.fromkeys(named))
    parts = ([f"all resources in {', '.join(whole)}"] if whole else []) + named[:6]
    return ", ".join(parts) + (f" and {len(named) - 6} more" if len(named) > 6 else "")


def _pods_behind(snap: Snapshot, svc: dict) -> list[dict]:
    selector = spec(svc).get("selector")
    if not selector:
        return []
    return [p for p in snap.get("pods") if namespace(p) == namespace(svc) and selects(selector, meta(p).get("labels"))]


def _service_pods(snap: Snapshot, svc: dict) -> str:
    if not spec(svc).get("selector"):
        return ""
    pods = _pods_behind(snap, svc)
    return (
        f"{sum(1 for p in pods if ready(p))} of {len(pods)} pods behind it are ready"
        if pods
        else "no pods match its selector"
    )


def _problem(snap: Snapshot, client: dict) -> tuple[str, str] | None:
    """(what is wrong, short form) for the Service a webhook calls, or None when it looks reachable or is not ours."""
    ref = client.get("service") or {}
    ns, svc_name = ref.get("namespace") or "", ref.get("name") or ""
    if not ns or not svc_name or client.get("url"):
        return None
    svc = next((s for s in snap.get("services") if namespace(s) == ns and name(s) == svc_name), None)
    if svc is None:
        return "does not exist", "missing"
    if spec(svc).get("type") == "ExternalName":
        return None
    port = ref.get("port") or 443
    ports = [p.get("port") for p in spec(svc).get("ports") or []]
    if ports and port not in ports:
        return f"has no port {port}", "port"
    slices = [
        s
        for s in snap.get("endpointslices")
        if namespace(s) == ns and (meta(s).get("labels") or {}).get("kubernetes.io/service-name") == svc_name
    ]
    ok = sum(
        1 for s in slices for e in s.get("endpoints") or [] if (e.get("conditions") or {}).get("ready") is not False
    )
    return ("has no ready endpoints", "endpoints") if ok == 0 else None


def _where(snap: Snapshot, hooks: list[dict], svc_ns: str) -> tuple[str, list[str]]:
    """Where the hooks apply: words, and the namespaces they match."""
    labels = _namespace_labels(snap, svc_ns)
    matched: set[str] = set()
    every = True
    for h in hooks:
        sel = h.get("namespaceSelector") or {}
        every = every and not sel
        matched |= {n for n, lab in labels.items() if selects(sel, lab)}
    if not matched:
        return "", []
    known = sorted(matched, key=lambda n: (n != "kube-system", n))
    if every:
        return "in every namespace", known
    shown = ", ".join(sorted(matched)[:5]) + (f" and {len(matched) - 5} more" if len(matched) > 5 else "")
    return f"in {shown}", known


def _bad_webhooks(snap: Snapshot) -> list[dict]:
    """One entry per (configuration, Service) whose Service cannot answer, with what it would block."""
    groups: dict[tuple, dict] = {}
    for key, kind in WEBHOOK_KINDS:
        for cfg in snap.get(key):
            if not _old_enough(snap, cfg):
                continue
            for h in cfg.get("webhooks") or []:
                client = h.get("clientConfig") or {}
                bad = _problem(snap, client)
                if not bad:
                    continue
                ref = client["service"]
                g = groups.setdefault(
                    (kind, name(cfg), ref["namespace"], ref["name"]),
                    {
                        "kind": kind,
                        "cfg": name(cfg),
                        "ns": ref["namespace"],
                        "svc": ref["name"],
                        "problem": bad[0],
                        "hooks": [],
                    },
                )
                g["hooks"].append(h)
    out = []
    for g in groups.values():
        hooks = g["hooks"]
        fail = [h for h in hooks if (h.get("failurePolicy") or "Fail") == "Fail"]
        scope = fail or hooks
        words, matched = _where(snap, scope, g["ns"])
        if not matched:
            continue  # its namespaceSelector matches no namespace here: it blocks nothing
        ops: set[str] = set()
        pairs: list[tuple[str, str]] = []
        for h in scope:
            o, r = _rule_sets(h)
            ops |= o
            pairs += [x for x in r if x not in pairs]
        if not ops and not pairs:
            continue
        out.append(
            {**g, "fail": bool(fail), "scope": scope, "where": words, "matched": matched, "ops": ops, "pairs": pairs}
        )
    return out


@check(AREA, needs=("validatingwebhookconfigurations", "mutatingwebhookconfigurations", "services", "endpointslices"))
def admission_webhook_unreachable(snap: Snapshot):
    """A webhook whose Service is gone or has nobody behind it: with failurePolicy Fail every matching write fails."""
    for g in _bad_webhooks(snap):
        ops = ", ".join(o for o in WRITE_OPS if o in g["ops"]) or "requests"
        pairs = g["pairs"]
        what = _describe(pairs)
        hooks = g["scope"]
        names = [h.get("name") or "?" for h in hooks]
        label = names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else "")
        timeouts = sorted({h.get("timeoutSeconds") or 10 for h in hooks})
        timeout = "/".join(f"{t}s" for t in timeouts)
        defaulted = " (the default)" if not any(h.get("timeoutSeconds") for h in hooks) else ""
        svc = f"{g['ns']}/{g['svc']}"
        pods = _service_pods(
            snap, next((s for s in snap.get("services") if namespace(s) == g["ns"] and name(s) == g["svc"]), {})
        )
        everything = _everything(pairs)
        broad = everything or any(_hits(pairs, r) for r in BROAD_RESOURCES)
        narrowed = any(h.get("objectSelector") or h.get("matchConditions") for h in hooks)
        # a selector may exclude exactly what it needs: then we cannot say it deadlocks itself
        own_ns = not narrowed and g["ns"] in g["matched"] and _hits(pairs, "pods") and "CREATE" in g["ops"]
        system = not narrowed and "kube-system" in g["matched"] and any(_hits(pairs, r) for r in SYSTEM_RESOURCES)
        if g["fail"]:
            severity = "broken"
            title = f"Admission webhook {label} blocks writes: its Service {svc} {g['problem']}"
            cause = (
                f"With failurePolicy Fail, every {ops} of {what} {g['where']} is rejected after waiting "
                f"{timeout} for an answer that cannot come."
            )
        else:
            severity = "at_risk" if broad else "notice"
            title = f"Admission webhook {label} slows writes: its Service {svc} {g['problem']}"
            cause = (
                f"With failurePolicy Ignore it does not block {what}, but each {ops} waits up to {timeout} "
                f"before it proceeds, so matching writes are slow and controllers may time out."
            )
        if system:
            cause += (
                " It also matches kube-system, so it can stall writes the control plane itself needs (the API "
                "server updates the extension-apiserver-authentication ConfigMap there at startup), a deadlock "
                "that can keep an API server from becoming ready."
            )
        if own_ns and g["fail"]:
            cause += (
                f" It also matches its own namespace ({g['ns']}), so its pods cannot be recreated while it is "
                f"down: it cannot recover on its own."
            )
        evidence = [
            f"failurePolicy {'Fail' if g['fail'] else 'Ignore'}, timeout {timeout}{defaulted}",
            f"matches {ops} of {what} {g['where']}",
            f"Service {svc} {g['problem']}" + (f" ({pods})" if pods else ""),
        ]
        if len(names) > 1:
            evidence.append("webhooks: " + ", ".join(names[:4]))
        if any(h.get("objectSelector") or h.get("matchConditions") for h in hooks):
            evidence.append("only objects matching its objectSelector or matchConditions are affected")
        command = f"kubectl -n {g['ns']} get endpointslices -l kubernetes.io/service-name={g['svc']}"
        if g["problem"] == "does not exist":
            step = (
                f"Recreate Service {svc}, or delete {g['kind']} {g['cfg']} if the software behind it was removed; "
                "webhook configurations are exempt from webhooks, so deleting it works even when writes fail."
            )
            command = f"kubectl get {g['kind']} {g['cfg']} -o yaml"
        elif everything or system or own_ns or broad:
            step = (
                f"Bring the pods behind {svc} back; if writes are already failing and they cannot start, delete "
                f"or disable {g['kind']} {g['cfg']} first (webhook configurations are exempt from webhooks)."
            )
        else:
            step = f"Bring the pods behind {svc} back; writes to {what} wait on it until then."
        yield Finding(
            "admission_webhook_unreachable",
            AREA,
            severity,
            f"{g['kind']}/{g['cfg']}",
            title,
            cause,
            step,
            command,
            evidence[:5],
            affects=len(g["matched"]),
        )


# ── admission webhooks that reach the whole cluster ───────────────────────────

SILENT = 60  # seconds
SILENT_UNSURE = 300  # seconds, without the API server's clock
TOGETHER = 60  # seconds


def _lease_webhooks(snap: Snapshot) -> list[dict]:
    """Webhooks in scope for these checks."""
    labels = _namespace_labels(snap, "kube-node-lease")["kube-node-lease"]
    out = []
    for key, kind in WEBHOOK_KINDS:
        for cfg in snap.get(key):
            for h in cfg.get("webhooks") or []:
                if ((h.get("failurePolicy") or "Fail") != "Fail" or h.get("objectSelector") or h.get("matchConditions")
                        or not selects(h.get("namespaceSelector") or {}, labels)):
                    continue
                rules = [r for r in h.get("rules") or [] if (r.get("scope") or "*") != "Cluster"
                         and {"UPDATE", "*"} & set(r.get("operations") or [])]
                _, pairs = _rule_sets({"rules": rules})
                if not _hits(pairs, "leases"):
                    continue
                client = h.get("clientConfig") or {}
                ref = client.get("service") or {}
                out.append({
                    "kind": kind, "cfg": name(cfg), "hook": h.get("name") or "?", "pairs": pairs,
                    "timeout": f"{h.get('timeoutSeconds') or 10}s", "born": ts(meta(cfg).get("creationTimestamp")),
                    "target": f"Service {ref.get('namespace')}/{ref.get('name')}" if ref else "the address it calls",
                    "dead": _problem(snap, client) is not None and _old_enough(snap, cfg)})
    return out


def _last_renewals(snap: Snapshot) -> list[float]:
    """When each node of the cluster last renewed its lease."""
    nodes = {name(n) for n in snap.get("nodes")}
    return [t for x in snap.get("leases") if name(x) in nodes and (t := ts(spec(x).get("renewTime")))]


def _stopped_together(renewed: list[float]) -> int:
    return sum(1 for t in renewed if max(renewed) - t <= TOGETHER)


def hanging_lease_webhooks(snap: Snapshot) -> tuple[list[dict], float]:
    """(webhooks that likely hang, seconds since the last sign of life)."""
    renewed = _last_renewals(snap)
    if not renewed:
        return [], 0.0
    age = (snap.server_now or snap.now) - max(renewed)
    if age < (SILENT if snap.server_now else SILENT_UNSURE) or _stopped_together(renewed) < 2:
        return [], age
    return [w for w in _lease_webhooks(snap) if w["born"] is None or w["born"] <= max(renewed) + 15], age


_LEASES = ("validatingwebhookconfigurations", "mutatingwebhookconfigurations", "leases", "nodes", "services",
           "endpointslices", "namespaces")


@check(AREA, needs=_LEASES)
def admission_webhook_not_answering(snap: Snapshot):
    """A webhook that has likely stopped answering."""
    hung, age = hanging_lease_webhooks(snap)
    if not hung or any(w["dead"] for w in hung):  # nothing behind one of them: admission_webhook_unreachable says it
        return
    renewed = _last_renewals(snap)
    n, together = len(renewed), _stopped_together(renewed)
    found: dict[tuple[str, str], dict] = {}
    for one in hung:
        found.setdefault((one["kind"], one["cfg"]), one)
    w, *others = found.values()
    silent = f"No node has renewed its lease for {_span(age)}, and {together} of {n} stopped within the same minute."
    if others:  # any of them would do this, and nothing the cluster keeps says which one did
        named = "; ".join(f"{o['kind']} {o['cfg']} (calls {o['target']})" for o in found.values())
        title = "An admission webhook is likely not answering, and every write it checks is refused"
        cause = (f"{silent} Each renewal must first be approved by these webhooks: {named}. The likely cause is that one of "
                 "them has stopped answering, even if its pods look ready.")
        step = ("Find which one it is: the API server's error for a refused write names the webhook. Restart the pods behind "
                "it; if that is refused too, delete its configuration (webhook configurations are exempt from webhooks).")
        command = "kubectl get validatingwebhookconfigurations,mutatingwebhookconfigurations"
    else:
        title = f"Admission webhook {w['hook']} is likely not answering, and every write it checks is refused"
        cause = (f"{silent} Each renewal must first be approved by this webhook, so the likely cause is that {w['target']} "
                 f"has stopped answering, even if its pods look ready. With failurePolicy Fail, every write of "
                 f"{_describe(w['pairs'])} it covers waits {w['timeout']} and is then refused.")
        step = (f"Restart the pods behind {w['target']}; if that is refused too, delete {w['kind']} {w['cfg']} (webhook "
                "configurations are exempt from webhooks). Then limit it to the namespaces and resources its policy is for.")
        command = f"kubectl get {w['kind']} {w['cfg']} -o yaml"
    yield Finding(
        "admission_webhook_not_answering", AREA, "broken", f"{w['kind']}/{w['cfg']}", title, cause, step, command,
        [f"{together} of {n} nodes stopped renewing their leases within the same minute; the last one did {_span(age)} ago"]
        + [f"webhook {o['hook']}: failurePolicy Fail, timeout {o['timeout']}, covers leases in kube-node-lease"
           for o in list(found.values())[:3]],
        affects=n)


@check(AREA, needs=_LEASES)
def admission_webhook_covers_nodes(snap: Snapshot):
    """A webhook whose failure would reach the whole cluster."""
    if hanging_lease_webhooks(snap)[0]:
        return
    risky: dict[tuple[str, str], dict] = {}
    for w in _lease_webhooks(snap):
        if not w["dead"]:
            risky.setdefault((w["kind"], w["cfg"]), w)
    for w in risky.values():
        yield Finding(
            "admission_webhook_covers_nodes", AREA, "at_risk", f"{w['kind']}/{w['cfg']}",
            f"If admission webhook {w['hook']} stops answering, every node goes silent with it",
            f"It checks {_describe(w['pairs'])} with failurePolicy Fail, and that includes the lease each node renews every "
            f"few seconds to say it is alive. If {w['target']} hangs or goes away, no node can report any more.",
            "Exclude kube-node-lease and kube-system with a namespaceSelector, or limit its rules to the resources its "
            "policy is about.",
            f"kubectl get {w['kind']} {w['cfg']} -o yaml",
            [f"webhook {w['hook']}: failurePolicy Fail, timeout {w['timeout']}, covers leases in kube-node-lease"])


@check(AREA, metrics=("webhook_p99",))
def admission_webhook_slow(snap: Snapshot):
    """Webhooks whose p99 latency eats most of their timeout: every matching write pays it."""
    limits: dict[str, tuple[float, str]] = {}
    for key, _ in WEBHOOK_KINDS:
        for cfg in snap.get(key):
            for h in cfg.get("webhooks") or []:
                limits[h.get("name") or ""] = (float(h.get("timeoutSeconds") or 10), h.get("failurePolicy") or "Fail")
    slow = []
    for labels, v in samples(snap, "webhook_p99"):
        hook = labels.get("name") or ""
        timeout, policy = limits.get(hook, (10.0, ""))
        if v >= max(2.0, timeout / 2):
            slow.append((hook, v, timeout, policy))
    if not slow:
        return
    slow.sort(key=lambda x: -x[1] / x[2])
    hook, v, timeout, policy = slow[0]
    near = any(v2 >= 0.9 * t for _, v2, t, _p in slow)
    more = f" and {len(slow) - 1} more" if len(slow) > 1 else ""
    yield Finding(
        "admission_webhook_slow",
        AREA,
        "at_risk",
        f"webhook/{hook}",
        f"Admission webhook {hook}{more} is slow: p99 {_dur(v)} of a {_dur(timeout)} timeout",
        "Every write it matches waits for it, and 1 in 100 of them takes this long or longer. "
        + (
            "That is close to the timeout, so a slower moment pushes requests over it and failurePolicy decides "
            "what happens to them."
            if near
            else "Under load that grows, and slow webhooks slow every controller that writes."
        ),
        "Look at the webhook's own pods (CPU, its backend calls); raise nothing until you know why it is slow.",
        "",
        [f"{h}: p99 {_dur(x)}, timeout {_dur(t)}" + (f", failurePolicy {p}" if p else "") for h, x, t, p in slow[:5]],
    )


# ── aggregated APIs ──────────────────────────────────────────────────────────

APISERVICE_CAUSES = {
    "MissingEndpoints": "its Service has no ready endpoints, so the pods behind it are not running or not ready",
    "EndpointsNotFound": "its Service has no endpoints, so the pods behind it are not running or not ready",
    "ServiceNotFound": "the Service it points to does not exist",
    "ServicePortError": "the Service does not have the port the APIService calls",
}


def _hpa_wants(hpa: dict) -> set[str]:
    out = set()
    for m in spec(hpa).get("metrics") or []:
        t = m.get("type")
        out.add(
            "metrics.k8s.io"
            if t in ("Resource", "ContainerResource")
            else (
                "custom.metrics.k8s.io"
                if t in ("Pods", "Object")
                else "external.metrics.k8s.io" if t == "External" else ""
            )
        )
    return out


@check(AREA, needs=("apiservices",), rank=60)
def apiservice_unavailable(snap: Snapshot):
    """An aggregated API (metrics-server and others) that the API server cannot reach."""
    groups: dict[tuple[str, str], list[dict]] = {}
    for a in snap.get("apiservices"):
        ref = spec(a).get("service")
        cond = condition(a, "Available")
        if not ref or cond.get("status") != "False" or not _old_enough(snap, a, ts(cond.get("lastTransitionTime"))):
            continue
        groups.setdefault((ref.get("namespace") or "", ref.get("name") or ""), []).append(a)
    for (ns, svc), items in groups.items():
        names = [name(a) for a in items]
        apis = {spec(a).get("group") or name(a).split(".", 1)[-1] for a in items}
        stops = []
        if "metrics.k8s.io" in apis:
            stops.append("kubectl top and CPU or memory autoscaling")
        if "custom.metrics.k8s.io" in apis:
            stops.append("autoscaling on custom metrics")
        if "external.metrics.k8s.io" in apis:
            stops.append("autoscaling on external metrics")
        if not stops:
            stops.append(f"everything served under {', '.join(sorted(apis))}")
        wanting = sum(1 for h in snap.get("horizontalpodautoscalers") if _hpa_wants(h) & apis)
        service = next((x for x in snap.get("services") if namespace(x) == ns and name(x) == svc), {})
        behind = _pods_behind(snap, service)
        covers = {f"{ns}/pod/{name(p)}" for p in behind if not ready(p)}
        selector = spec(service).get("selector") or {}
        command = (
            f"kubectl -n {ns} get pods -l " + ",".join(f"{k}={v}" for k, v in selector.items())
            if selector and all(isinstance(v, str) and re.fullmatch(r"[\w.\-/]+", v) for v in selector.values())
            else f"kubectl -n {ns} get endpointslices -l kubernetes.io/service-name={svc}"
        )
        conds = [condition(a, "Available") for a in items]
        reason = conds[0].get("reason") or ""
        why = APISERVICE_CAUSES.get(reason)
        if not why and reason == "FailedDiscoveryCheck":
            why = (
                "the API server cannot reach it or gets an invalid answer (likely a network policy, firewall or "
                "security group between the control plane and the pod, or a certificate problem)"
            )
        cause = f"{why[0].upper()}{why[1:]}." if why else f"The API server reports {reason or 'it is not Available'}."
        cause += " While it is down, `kubectl api-resources` shows errors and namespace deletion can stall."
        if wanting:
            cause += f" {wanting} HorizontalPodAutoscaler{'s' if wanting != 1 else ''} depend on it."
        if len(names) > 1:
            cause = f"Also unavailable: {', '.join(names[1:4])}. " + cause
        title = (
            f"The API {names[0]} is unavailable, so {' and '.join(stops)} stop working"
            if len(names) == 1
            else f"{len(names)} aggregated APIs ({names[0]} and more) are unavailable, so "
            f"{' and '.join(stops)} stop working"
        )
        yield Finding(
            "apiservice_unavailable",
            AREA,
            "broken",
            f"apiservice/{names[0]}",
            title,
            cause,
            f"Get {svc} in {ns} serving again: check its pods and logs, and that the API server can reach them.",
            command,
            [
                _cut(
                    f"{name(a)}: {condition(a, 'Available').get('reason')}: "
                    f"{condition(a, 'Available').get('message')}"
                )
                for a in items[:5]
            ],
            affects=wanting,
            covers=covers,
        )


# ── API server health and metrics ────────────────────────────────────────────

HEALTH_MEANING = {
    "etcd": "the API server cannot read etcd",
    "etcd-readiness": "the API server cannot read etcd",
    "informer-sync": "its caches have not synced yet",
    "shutdown": "it is shutting down",
}


@check(AREA, needs=("health",))
def apiserver_health_failing(snap: Snapshot):
    """Entries of /readyz that are not ok."""
    failing = {
        k: v for k, v in snap.health.items() if str(v).strip().lower() != "ok" and not str(v).lower().startswith("ok")
    }
    if not failing:
        return
    names = list(failing)
    meanings = []
    for k in names:
        meaning = HEALTH_MEANING.get(k) or (
            "a startup hook of the API server has not completed" if k.startswith("poststarthook/") else ""
        )
        if meaning and meaning not in meanings:
            meanings.append(meaning)
    cause = "The API server's own readiness check fails" + (": " + "; ".join(meanings) if meanings else "") + "."
    evidence = [_cut(f"[-]{k}: {v}") for k, v in failing.items()][:5]
    hooks = [g for g in _bad_webhooks(snap) if g["fail"]]
    if hooks and any(k.startswith("poststarthook/") for k in names):
        g = hooks[0]
        cause += (
            f" A failing start hook can be a webhook blocking its writes: {g['kind']} {g['cfg']} cannot reach "
            f"{g['ns']}/{g['svc']}."
        )
        evidence = evidence[:4] + [f"webhook {g['cfg']} cannot reach {g['ns']}/{g['svc']} and has failurePolicy Fail"]
    yield Finding(
        "apiserver_health_failing",
        AREA,
        "broken",
        "apiserver/readyz",
        f"The API server reports itself not ready: {', '.join(names[:4])}"
        + (f" and {len(names) - 4} more" if len(names) > 4 else ""),
        cause,
        "Read the API server logs for the failing entry; for etcd, check the etcd pods and disk first.",
        "kubectl get --raw '/readyz?verbose'",
        evidence,
    )


@check(AREA, metrics=("api_errors",))
def apiserver_errors(snap: Snapshot):
    """5xx answers as a share of all API requests."""
    values = [v for _, v in samples(snap, "api_errors")]
    if not values or max(values) < 0.01:
        return
    v = max(values)
    yield Finding(
        "apiserver_errors",
        AREA,
        "broken" if v >= 0.05 else "at_risk",
        "apiserver/errors",
        f"The API server is answering {_pct(v)} of requests with a 5xx error",
        "Server-side failures from the API server: likely etcd trouble, a failing webhook or overload.",
        "Find which verbs and resources fail, then check etcd and admission webhooks.",
        "kubectl get --raw '/readyz?verbose'",
        [f"5xx share of requests over 5 minutes: {_pct(v)}"],
    )


@check(AREA, metrics=("api_p99",))
def apiserver_slow(snap: Snapshot):
    """p99 latency per verb: writes and reads over 2 seconds, lists over 30 seconds."""
    worst: dict[str, float] = {}
    for labels, v in samples(snap, "api_p99"):
        verb = labels.get("verb") or "?"
        worst[verb] = max(v, worst.get(verb, 0.0))
    slow = {}
    for verb, v in worst.items():
        limit = 30.0 if verb == "LIST" else 2.0
        if v >= limit:
            slow[verb] = v
    if not slow:
        return
    order = sorted(slow, key=lambda k: -slow[k])
    broken = any(v >= 10 and k != "LIST" for k, v in slow.items())
    yield Finding(
        "apiserver_slow",
        AREA,
        "broken" if broken else "at_risk",
        "apiserver/latency",
        "The API server is slow: p99 " + ", ".join(f"{k} {_dur(slow[k])}" for k in order[:3]),
        "Requests take seconds. Likely causes: a slow admission webhook, a slow etcd disk, or a huge LIST of one "
        "resource.",
        "Check the webhooks and etcd latency first; then which resource is listed so often.",
        "",
        [f"{k} p99 {_dur(slow[k])}" for k in order[:5]],
    )


@check(AREA, metrics=("etcd_fsync_p99",))
def etcd_slow_disk(snap: Snapshot):
    """etcd waits for the disk on every write: over 100 ms at the 99th percentile starts to cause trouble."""
    values = [v for _, v in samples(snap, "etcd_fsync_p99")]
    if not values or max(values) < 0.1:
        return
    v = max(values)
    yield Finding(
        "etcd_slow_disk",
        AREA,
        "broken" if v >= 0.5 else "at_risk",
        "etcd/disk",
        f"etcd disk writes are slow: p99 WAL fsync is {_dur(v)}",
        "etcd waits for the disk before it answers any write; this slow, leader elections and API timeouts follow. "
        "Likely a slow or shared disk (a noisy neighbour, a throttled cloud volume).",
        "Check the etcd disk's IOPS and latency, and what else uses it.",
        "",
        [f"etcd_disk_wal_fsync p99 over 5 minutes: {_dur(v)} (healthy is under 10ms)"],
    )


def _top_objects(snap: Snapshot) -> list[tuple[str, float]]:
    top: dict[str, float] = {}
    for labels, v in samples(snap, "storage_objects"):
        res = labels.get("resource") or ""
        if res and res != "events" and not res.startswith("events."):
            top[res] = max(v, top.get(res, 0.0))
    return sorted(top.items(), key=lambda kv: -kv[1])


@check(AREA, metrics=("etcd_db_used",))
def etcd_space_low(snap: Snapshot):
    """etcd's database against its size limit: at 100% it goes read-only and the cluster cannot change."""
    values = [v for _, v in samples(snap, "etcd_db_used")]
    if not values or max(values) < 0.8:
        return
    v = max(values)
    evidence = [f"etcd database is {_pct(v)} of its quota"]
    top = _top_objects(snap)
    if top:
        evidence.append(f"most objects: {top[0][0]} ({top[0][1]:.0f})")
    yield Finding(
        "etcd_space_low",
        AREA,
        "broken" if v >= 1.0 else "at_risk",
        "etcd/space",
        f"etcd's database is {_pct(v)} of its size limit" if v < 1.0 else "etcd is out of space and refuses writes",
        "At 100% of its quota etcd raises an alarm and goes read-only: nothing in the cluster can be created or "
        "changed until space is freed (the size counts free pages too, so a defragmentation can win some back). "
        "Usually one resource type has far too many objects, or old revisions were never compacted."
        + (f" The largest is {top[0][0]}." if top else ""),
        "Find what fills it (object counts per resource), delete the excess, then compact and defragment etcd.",
        "",
        evidence,
    )


@check(AREA, metrics=("storage_objects",))
def etcd_object_bloat(snap: Snapshot):
    """One resource with hundreds of thousands of objects: its LISTs time out and etcd fills (not events: see
    event_storm)."""
    top = _top_objects(snap)
    if not top or top[0][1] < 100_000:
        return
    res, n = top[0]
    yield Finding(
        "etcd_object_bloat",
        AREA,
        "at_risk" if n >= 300_000 else "notice",
        f"resource/{res}",
        f"{res} has {n:,.0f} objects in etcd",
        "Listing that many objects is slow and times out, which stalls everything that lists them (controllers, "
        "namespace deletion), and etcd stores all of them. Usually something creates them without ever cleaning up "
        "(a controller with no TTL).",
        f"Find what creates {res} and why they are not expired; delete in small batches.",
        "",
        [f"{k}: {v:.0f} objects" for k, v in top[:3]],
    )


# ── control-plane pods ───────────────────────────────────────────────────────

COMPONENTS = ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler")


def _component(pod: dict) -> str:
    if namespace(pod) != "kube-system":
        return ""
    labels = meta(pod).get("labels") or {}
    if labels.get("tier") == "control-plane" and labels.get("component") in COMPONENTS:
        return labels["component"]
    annotations = meta(pod).get("annotations") or {}
    return next(
        (c for c in COMPONENTS if name(pod).startswith(c + "-") and "kubernetes.io/config.mirror" in annotations), ""
    )


def _probe_words(pod: dict, container: str) -> str:
    c = next((c for c in spec(pod).get("containers") or [] if c.get("name") == container), {})
    p = c.get("livenessProbe") or {}
    if not p:
        return ""
    kind = (
        "exec" if p.get("exec") else "httpGet" if p.get("httpGet") else "tcpSocket" if p.get("tcpSocket") else "probe"
    )
    return (
        f"livenessProbe {kind}: failureThreshold {p.get('failureThreshold', 3)}, "
        f"timeout {p.get('timeoutSeconds', 1)}s, period {p.get('periodSeconds', 10)}s"
    )


def _killed_by_probe(snap: Snapshot, pod: dict) -> list[dict]:
    """Liveness-probe kills of this pod in the last 30 minutes."""
    return [
        e
        for e in events_about(
            snap, kind="Pod", name=name(pod), namespace=namespace(pod), reasons=("Unhealthy", "Killing"), within=1800
        )
        if "liveness" in (e.get("message") or "").lower()
    ]


def _trouble(snap: Snapshot, pod: dict) -> dict | None:
    """What is wrong with one control-plane pod: a restart loop now, or not ready for a while.

    A restart count alone says nothing: minikube and rebooted kubeadm nodes have them on healthy pods. It is a loop when
    the kubelet is backing off (CrashLoopBackOff), or the pod is not Ready after restarting minutes ago, or the kubelet
    is seen killing it again and again for failing its liveness probe."""
    for cs in status(pod).get("containerStatuses") or []:
        waiting = (cs.get("state") or {}).get("waiting") or {}
        last = (cs.get("lastState") or {}).get("terminated") or {}
        finished = ts(last.get("finishedAt"))
        restarts = cs.get("restartCount") or 0
        recent = finished is not None and snap.now - finished <= 1800
        if waiting.get("reason") != "CrashLoopBackOff":
            if restarts < 3 or not recent:
                continue
            state = condition(pod, "Ready").get("status")
            if state == "True" and sum(e.get("count") or 1 for e in _killed_by_probe(snap, pod)) < 2:
                continue  # healthy now, and nothing says the kubelet keeps killing it
            if state not in ("True", "False"):
                continue  # no Ready condition yet: unknown, not a loop
        return {
            "kind": "loop",
            "container": cs.get("name") or "",
            "restarts": restarts,
            "last": last,
            "finished": finished,
            "waiting": waiting.get("reason") or "",
        }
    rdy = condition(pod, "Ready")
    if rdy.get("status") == "False" and not meta(pod).get("deletionTimestamp"):
        since = ts(rdy.get("lastTransitionTime"))
        if since is not None and snap.now - since >= NEW:
            return {"kind": "unready", "since": since}
    return None


@check(AREA, needs=("pods",), rank=10)
def control_plane_pod_restarting(snap: Snapshot):
    """etcd, the API server, the scheduler or the controller manager restarting in a loop or not ready. Only
    self-managed clusters show these pods; on a managed control plane there is nothing to see here."""
    by_node: dict[str, list[tuple[str, dict, dict]]] = {}
    down = {
        name(n) for n in snap.get("nodes") if condition(n, "Ready").get("status") in ("False", "Unknown")
    }  # their pods are the nodes area's findings, not a control-plane fault
    node_pods: dict[str, list[tuple[str, dict, dict]]] = {}
    for p in snap.get("pods"):
        comp = _component(p)
        if comp:
            node_pods.setdefault(spec(p).get("nodeName") or name(p), []).append((comp, p, {}))
        if comp and spec(p).get("nodeName") in down:
            continue
        trouble = _trouble(snap, p) if comp else None
        if trouble:
            by_node.setdefault(spec(p).get("nodeName") or name(p), []).append((comp, p, trouble))
    for node, items in by_node.items():
        items.sort(key=lambda it: COMPONENTS.index(it[0]))
        comp, pod, t = items[0]
        pod_name = name(pod)
        evidence = []
        extra = [
            f"{c} ({tr.get('restarts', 0)} restarts)" if tr["kind"] == "loop" else f"{c} (not ready)"
            for c, _, tr in items[1:]
        ]
        if t["kind"] == "unready":
            yield Finding(
                "control_plane_pod_restarting",
                AREA,
                "broken",
                _ref("pod", pod),
                f"{comp} on {node} has not been ready for {_span(snap.now - t['since'])}",
                f"The pod is running but its readiness probe fails, so it takes no traffic. {comp} is not serving.",
                f"Read its log and probe: kubectl -n kube-system describe pod {pod_name}.",
                f"kubectl -n kube-system describe pod {pod_name}",
                ([f"also not ready: {', '.join(extra)}"] if extra else []),
                covers={f"kube-system/pod/{name(x)}" for _, x, _ in items},
            )
            continue
        last, restarts = t["last"], t["restarts"]
        events = events_about(
            snap, kind="Pod", name=pod_name, namespace="kube-system", reasons=("Unhealthy", "Killing")
        )
        liveness = [e for e in events if "liveness" in (e.get("message") or "").lower()]  # newest first
        probe = _probe_words(pod, t["container"])
        evidence.append(
            f"restartCount {restarts}"
            + (
                f", last exit code {last.get('exitCode')} ({last.get('reason')}) "
                f"{_span(snap.now - t['finished'])} ago"
                if t["finished"]
                else ""
            )
        )
        if t["waiting"]:
            evidence.append(f"state: {t['waiting']}")
        if liveness:
            evidence.append(_cut(f"{liveness[0].get('reason')}: {liveness[0].get('message')}"))
        if probe:
            evidence.append(probe)
        if comp == "etcd":
            fsync = [v for _, v in samples(snap, "etcd_fsync_p99")]
            if fsync and max(fsync) >= 0.1:
                evidence.append(f"etcd fsync p99 {_dur(max(fsync))}")
        if extra:
            evidence.append(f"also restarting: {', '.join(extra)}")
        for c, x, _ in node_pods.get(node, []):  # healthy again, but it went down with it
            if all(x is not y for _, y, _ in items):
                for cs in status(x).get("containerStatuses") or []:
                    end = ts(((cs.get("lastState") or {}).get("terminated") or {}).get("finishedAt"))
                    if end is not None and snap.now - end <= 1800 and (cs.get("restartCount") or 0) >= 3:
                        evidence.append(
                            f"{c} restarted {_span(snap.now - end)} ago ({cs.get('restartCount')} restarts)"
                        )
        if last.get("reason") == "OOMKilled":
            title = f"{comp} on {node} keeps getting OOMKilled ({restarts} restarts)"
            cause = (
                f"{comp} runs out of memory and is killed. Likely a memory limit that is too low or the node "
                "short of memory, often after the cluster grew."
            )
            step = "Raise or remove its memory limit in the static pod manifest, or free memory on the node."
        elif liveness:
            title = f"{comp} on {node} keeps restarting: the kubelet kills it for failing its liveness probe"
            cause = (
                f"The kubelet restarts it because its liveness probe fails; the process itself exits "
                f"{'cleanly' if last.get('exitCode') == 0 else 'when told to'} (exit code {last.get('exitCode')}). "
                f"Likely the probe is too strict for a slow node or disk rather than {comp} being broken."
            )
            step = (
                "Read the previous container's log and run the probe's command by hand: if it passes, loosen the "
                "probe's timeout in the static pod manifest; if it fails, fix what it reports."
            )
        else:
            title = f"{comp} on {node} is crash-looping" + (f" ({t['waiting']})" if t["waiting"] else "")
            cause = (
                f"{comp} exits (code {last.get('exitCode')}, {last.get('reason') or 'no reason given'}) and the "
                "kubelet restarts it. The previous container's log says why."
            )
            step = (
                "Read the previous container's log; a recent manifest, certificate or etcd change is the usual cause."
            )
        yield Finding(
            "control_plane_pod_restarting",
            AREA,
            "broken",
            _ref("pod", pod),
            title,
            cause,
            step,
            f"kubectl -n kube-system logs {pod_name} --previous" + (f" -c {t['container']}" if t["container"] else ""),
            evidence[:5],
            covers={f"kube-system/pod/{name(x)}" for _, x, _ in items},
        )


# ── namespaces stuck Terminating ─────────────────────────────────────────────

NAMESPACE_CAUSES = (  # (condition type, what it means, what to do)
    (
        "NamespaceDeletionDiscoveryFailure",
        "An aggregated API is not answering, and namespace deletion must list every " "API group before it can finish.",
        "Fix the unavailable aggregated API named in the message (see "
        "`kubectl get apiservices`); the deletion then completes by itself.",
    ),
    (
        "NamespaceDeletionGroupVersionParsingFailure",
        "An API group of the cluster could not be read, so the deletion " "cannot list what is left.",
        "Fix the APIService named in the message; the deletion then completes by itself.",
    ),
    (
        "NamespaceDeletionContentFailure",
        "Deleting some objects failed (often an admission webhook or finalizer).",
        "Fix what the message names; the deletion then completes by itself.",
    ),
    (
        "NamespaceFinalizersRemaining",
        "Objects in it still have finalizers whose controller is gone or stuck.",
        "Bring that controller back so it can run its finalizer; do not force-remove finalizers unless you know what "
        "they were guarding.",
    ),
    (
        "NamespaceContentRemaining",
        "Objects in it have not been deleted yet (pods on a dead node, volumes in use).",
        "Look at the objects the message names and why they do not go away; do not force-remove finalizers.",
    ),
)


@check(AREA, needs=("namespaces",))
def namespace_stuck_terminating(snap: Snapshot):
    """Namespaces that have been deleting for a long time, with the reason Kubernetes gives."""
    groups: dict[str, list[tuple[dict, list[dict]]]] = {}
    for ns in snap.get("namespaces"):
        deleted = ts(meta(ns).get("deletionTimestamp"))
        if deleted is None or snap.now - deleted < 600:
            continue
        true = [
            c
            for c in status(ns).get("conditions") or []
            if c.get("status") == "True" and any(c.get("type") == t for t, _, _ in NAMESPACE_CAUSES)
        ]
        key = next((t for t, _, _ in NAMESPACE_CAUSES if any(c.get("type") == t for c in true)), "")
        groups.setdefault(key, []).append((ns, true))
    for key, items in groups.items():
        meaning, step = next(
            ((m, s) for t, m, s in NAMESPACE_CAUSES if t == key),
            (
                "Kubernetes has posted no reason yet.",
                "Look at what is left in the namespace: " "`kubectl api-resources --verbs=list --namespaced -o name`.",
            ),
        )
        names = [name(ns) for ns, _ in items]
        oldest = min(ts(meta(ns).get("deletionTimestamp")) for ns, _ in items)
        title = (
            f"Namespace {names[0]} has been stuck Terminating for {_span(snap.now - oldest)}"
            if len(names) == 1
            else f"{len(names)} namespaces are stuck Terminating ({', '.join(names[:3])}"
            f"{' and more' if len(names) > 3 else ''})"
        )
        evidence = []
        for ns, true in items[:3]:
            for c in true[:2]:
                evidence.append(_cut(f"{name(ns)}: {c.get('type')}: {c.get('message')}"))
        if not evidence:
            evidence = [f"{n}: no deletion condition posted" for n in names[:3]]
        yield Finding(
            "namespace_stuck_terminating",
            AREA,
            "at_risk",
            f"namespace/{names[0]}",
            title,
            meaning,
            step,
            f"kubectl get namespace {names[0]} -o yaml",
            evidence[:5],
            affects=len(names) - 1,
            namespaces=names,
        )


# ── event storms ─────────────────────────────────────────────────────────────


@check(AREA, needs=("events",))
def event_storm(snap: Snapshot):
    """One object writing most of the cluster's events, fast: each distinct event is an object in etcd."""
    total = 0.0
    per: dict[tuple, dict] = {}
    for e in snap.get("events"):
        at = event_time(e)
        if at and at < snap.now - 3600:
            continue
        n = e.get("count") or (e.get("series") or {}).get("count") or 1
        about = e.get("involvedObject") or e.get("regarding") or {}
        key = (about.get("kind") or "", about.get("namespace") or "", about.get("name") or "")
        first = ts(e.get("firstTimestamp")) or ts(e.get("eventTime")) or at or snap.now - 3600
        scaled = bool(at and at - first > 3600)
        if scaled:  # the count is for the event's whole life: take the share that falls in one hour
            n = n * 3600 / (at - first)
            first = at - 3600
        d = per.setdefault(key, {"n": 0.0, "first": snap.now, "reasons": {}, "msg": {}, "scaled": False})
        d["n"] += n
        d["scaled"] = d["scaled"] or scaled
        d["first"] = min(d["first"], first)
        reason = e.get("reason") or "?"
        d["reasons"][reason] = d["reasons"].get(reason, 0) + n
        d["msg"].setdefault(reason, e.get("message") or e.get("note") or "")
        total += n
    if not per or not total:
        return
    key = max(per, key=lambda k: per[k]["n"])
    d = per[key]
    rate = d["n"] / min(3600.0, max(60.0, snap.now - d["first"]))
    if not key[2] or d["n"] < 1000 or d["n"] / total < 0.5 or rate < 0.5:
        return
    kind, ns, obj = key
    reason = max(d["reasons"], key=d["reasons"].get)
    ref = f"{kind.lower()}/{ns}/{obj}" if ns else f"{kind.lower()}/{obj}"
    yield Finding(
        "event_storm",
        AREA,
        "at_risk" if d["n"] >= 10_000 else "notice",
        ref,
        f"{ref} wrote {d['n'] / total * 100:.0f}% of the cluster's events "
        f"({'about ' if d['scaled'] else ''}{d['n']:.0f} in the last hour)",
        f"Something keeps retrying a failing operation on it ({reason}); the events cost the API server and etcd "
        "writes, and hide other events.",
        "Fix or stop whatever fails on that object.",
        (
            f"kubectl -n {ns} get events --field-selector involvedObject.name={obj}"
            if ns
            else f"kubectl get events -A --field-selector involvedObject.name={obj}"
        ),
        [_cut(f"{r}: {d['msg'][r]} (x{c:.0f})") for r, c in sorted(d["reasons"].items(), key=lambda kv: -kv[1])[:3]],
        namespaces=[ns] if ns else [],
        covers={f"{ns}/pod/{obj}"} if kind == "Pod" and ns else set(),
    )
