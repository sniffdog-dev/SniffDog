"""Read-only views of the cluster and of Prometheus, shaped for an agent's context window.

Nothing here can change anything: list/read calls only. Log lines go through the runtime's
injection boundary filter and secret redaction before any model sees them, and every result is
capped so one noisy pod cannot flood the context.
"""

from __future__ import annotations

import functools
import json
import re
import time
from typing import Callable

from backend.harness import kinds, kube, views
from backend.harness.casualties import ts as seconds_of
from backend.harness.checks.base import event_time
from backend.harness.masking import mask_text
from backend.harness.model import sanitize_log_lines
from backend.harness.sandboxes import referenced

MAX_CHARS = 6000
_HARMLESS = re.compile(r"(?i)[+-]?\d{1,12}(\.\d{1,6})?\s?([a-z]{1,3}|%)?|true|false|on|off|yes|no|enabled|disabled")
_SECRET_NAME = re.compile(r"(?i)pass|pwd|key|dsn|cred|auth|secret|token|salt|\bpin\b|_pin|pin_|code")
DOWN_SECONDS = 20  # after a connection-level failure, answer the same way at once instead of trying again
UNREAD = "could not be read"
CONFIG_MAPS = 6  # ConfigMaps read for one workload

# what an agent may call each kind; Secrets are deliberately not among them
_KINDS = {
    "pod": "pod", "pods": "pod", "po": "pod", "deployment": "deployment", "deployments": "deployment",
    "deploy": "deployment", "statefulset": "statefulset", "statefulsets": "statefulset", "sts": "statefulset",
    "daemonset": "daemonset", "daemonsets": "daemonset", "ds": "daemonset", "event": "event", "events": "event", "service": "service", "services": "service",
    "svc": "service", "configmap": "configmap", "configmaps": "configmap", "cm": "configmap",
    "replicaset": "replicaset", "replicasets": "replicaset", "rs": "replicaset", "networkpolicy": "networkpolicy",
    "networkpolicies": "networkpolicy", "netpol": "networkpolicy", "resourcequota": "resourcequota",
    "resourcequotas": "resourcequota", "quota": "resourcequota",
}
_LISTABLE = ("pods, deployments, statefulsets, daemonsets, events, services, configmaps, replicasets, networkpolicies or "
             "resourcequotas")
_DESCRIBABLE = "deployment, statefulset, daemonset, pod, service, configmap, networkpolicy or resourcequota"


class ToolProblem(RuntimeError):
    """A failure to give the agent in plain words: what is wrong and what to do. ``lasting`` means the next
    call would fail the same way, so the agent should stop trying and tell the person."""

    def __init__(self, problem: str, fix: str = "", lasting: bool = False) -> None:
        super().__init__(f"{problem} {fix}".strip())
        self.problem, self.fix, self.lasting = problem, fix, lasting


def _explained(fn):
    """Cluster reads raise ToolProblem for the failures a person can fix; a dead connection is remembered briefly."""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if self._down and time.monotonic() < self._down[0]:
            raise self._down[1]
        try:
            return fn(self, *args, **kwargs)
        except ToolProblem:
            raise
        except Exception as exc:  # noqa: BLE001
            lasting = kube.is_connection_problem(exc)
            if not lasting and getattr(exc, "status", None) is None:
                raise  # not the cluster's doing: let the caller report it as it is
            problem, fix = kube.explain(exc, context=kube.current_context())
            if getattr(exc, "status", None) == 404 and fn.__name__ == "describe":
                problem, fix = self._elsewhere(*args, **kwargs) or (problem, fix)
            err = ToolProblem(problem, fix, lasting)
            if lasting:
                self._down = (time.monotonic() + DOWN_SECONDS, err)
            raise err from exc

    return wrapper


def _cap(text: str) -> str:
    return text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + f"\n… [{len(text) - MAX_CHARS} more chars truncated]"


def _age(ts) -> str:
    """How long ago a time in the API's form was, to one unit."""
    at = seconds_of(ts)
    if not at:
        return "-"
    secs = max(0.0, time.time() - at)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{int(secs // n)}{unit}"
    return f"{int(secs)}s"


class ClusterReader:
    def __init__(self, core=None, apps=None, prometheus_url: str | None = None, networking=None,
                 discovery=None) -> None:
        self._core, self._apps, self._api = core, apps, None
        self._networking, self._discovery = networking, discovery
        # None: use SNIFFDOG_PROMETHEUS_URL, else the Prometheus found in the cluster. "": no Prometheus (tests).
        self.prometheus_url = prometheus_url
        self._down: tuple[float, ToolProblem] | None = None

    def _clients(self):
        if self._core is None:
            from kubernetes import client

            self._api = kube.api_client()
            self._core, self._apps = client.CoreV1Api(self._api), client.AppsV1Api(self._api)
        return self._core, self._apps

    def _net(self):
        if self._networking is None:
            from kubernetes import client

            self._networking = client.NetworkingV1Api(self._api or kube.api_client())
        return self._networking

    def _endpoints(self, namespace: str, service: str) -> dict | str:
        if self._discovery is False:
            return UNREAD
        try:
            if self._discovery is None:
                from kubernetes import client

                self._discovery = client.DiscoveryV1Api(self._api or kube.api_client())
            slices = self._discovery.list_namespaced_endpoint_slice(
                namespace, label_selector=f"kubernetes.io/service-name={service}")
            return views.endpoint_counts(views.as_dict(slices).get("items") or [])
        except Exception:  # noqa: BLE001 - said as unknown, never as "none"
            return UNREAD

    def settings_now(self, namespace: str, deployment: str, container: str) -> Callable[[str, str], str]:
        """(kind, name) -> what this container has now, for the person approving a change. Kinds: env, limit, request, image.
        A value from a Secret is never read. Any other is shown only when it is plainly harmless (a number, a size, a time,
        a switch): a list of names that mean "secret" is never complete."""
        _, apps = self._clients()
        kind, plain = kinds.split(deployment)
        found = views.as_dict(getattr(apps, kinds.READ[kind])(plain, namespace, _request_timeout=5))
        c = next(c for c in found["spec"]["template"]["spec"]["containers"] if c["name"] == container)

        def now(kind: str, name: str = "") -> str:
            if kind == "image":
                return c.get("image") or "(not set)"
            if kind in ("limit", "request"):
                return str(((c.get("resources") or {}).get(f"{kind}s") or {}).get(name) or f"(no {kind})")
            e = next((e for e in c.get("env") or [] if e.get("name") == name), None)
            if e is None:
                return "(not set here)" if c.get("envFrom") else "(not set)"
            if source := e.get("valueFrom"):
                return ("(from a Secret)" if source.get("secretKeyRef") else
                        "(from a ConfigMap)" if source.get("configMapKeyRef") else "(from the pod)")
            value = str(e.get("value") or "")
            return value if _HARMLESS.fullmatch(value) and not _SECRET_NAME.search(name) else "(hidden)" if value else "(empty)"

        return now

    @_explained
    def get(self, kind: str, namespace: str = "default") -> str:
        core, apps = self._clients()
        asked = kind
        kind = _KINDS.get(kind.lower(), kind.lower())
        lines, failing = [], set()
        if kind == "pod":
            for p in views.as_dict(core.list_namespaced_pod(namespace)).get("items") or []:
                status = p.get("status") or {}
                st = status.get("containerStatuses") or []
                restarts = sum(c.get("restartCount") or 0 for c in st)
                ready = sum(1 for c in st if c.get("ready"))
                waiting = [w["reason"] for c in st if (w := (c.get("state") or {}).get("waiting")) and w.get("reason")]
                lines.append(f"{p['metadata']['name']}  {ready}/{len(st)}  {next(iter(waiting), status.get('phase'))}  "
                             f"restarts={restarts}  age={_age(p['metadata'].get('creationTimestamp'))}")
                if ready < len(st) and (restarts or waiting and waiting[0] not in ("ContainerCreating", "PodInitializing")):
                    failing |= {o["name"] for o in p["metadata"].get("ownerReferences") or [] if o.get("kind") == "ReplicaSet"}
            lines = self._what_changed_for(namespace, failing) + lines
        elif kind == "deployment":
            for d in views.as_dict(apps.list_namespaced_deployment(namespace)).get("items") or []:
                lines.append(f"{d['metadata']['name']}  ready={(d.get('status') or {}).get('readyReplicas') or 0}/"
                             f"{(d.get('spec') or {}).get('replicas')}  age={_age(d['metadata'].get('creationTimestamp'))}")
        elif kind in kinds.KINDS:
            for w in views.as_dict(getattr(apps, kinds.LIST[kind])(namespace)).get("items") or []:
                seen = kinds.like_deployment(kind, w)
                lines.append(f"{w['metadata']['name']}  ready={(seen.get('status') or {}).get('readyReplicas') or 0}/"
                             f"{seen['spec'].get('replicas')}")
        elif kind == "event":
            return self.events(namespace)
        elif kind == "service":
            for svc in views.as_dict(core.list_namespaced_service(namespace)).get("items") or []:
                v = views.service_view(svc, self._endpoints(namespace, svc["metadata"]["name"]))
                ends = v.get("endpoints")
                selector = ",".join(f"{k}={x}" for k, x in (v.get("selector") or {}).items()) or "(none)"
                ports = ",".join(f"{p.get('port')}->{p.get('targetPort', p.get('port'))}" for p in v.get("ports") or [])
                said = ends if isinstance(ends, str) else f"{ends['ready']} ready, {ends['not_ready']} not ready"
                lines.append(f"{v['name']}  {v.get('type') or 'ClusterIP'}  selector={selector}  ports={ports}  "
                             f"endpoints: {said}")
        elif kind == "configmap":
            for cm in views.as_dict(core.list_namespaced_config_map(namespace)).get("items") or []:
                v = views.configmap_view(cm, values=False)
                lines.append(f"{v['name']}  keys: {', '.join(v.get('keys', []) + v.get('binary_keys', [])) or '(none)'}")
        elif kind == "replicaset":
            for rs in views.as_dict(apps.list_namespaced_replica_set(namespace)).get("items") or []:
                spec, pod = rs.get("spec") or {}, ((rs.get("spec") or {}).get("template") or {}).get("spec") or {}
                images = ", ".join(c.get("image") or "?" for c in pod.get("containers") or [])
                lines.append(f"{rs['metadata']['name']}  revision={views.revision_of(rs)}  "
                             f"ready={(rs.get('status') or {}).get('readyReplicas') or 0}/{spec.get('replicas')}  "
                             f"images={images}")
        elif kind == "networkpolicy":
            for policy in views.as_dict(self._net().list_namespaced_network_policy(namespace)).get("items") or []:
                v = views.policy_view(policy)
                lines.append(f"{v['name']}  selects={json.dumps(v['podSelector'])}  "
                             f"types={','.join(v.get('policyTypes') or [])}")
        elif kind == "resourcequota":
            for quota in views.as_dict(core.list_namespaced_resource_quota(namespace)).get("items") or []:
                v = views.quota_view(quota)
                used = v.get("used") or {}
                lines.append(f"{v['name']}  " + "  ".join(f"{k}: {used.get(k, '?')}/{x}"
                                                          for k, x in (v.get("hard") or {}).items()))
        else:
            return f"unsupported kind '{asked}': use {_LISTABLE}"
        return _cap("\n".join(lines) or f"no {kind}s in {namespace}" + self._others(kind))

    def _what_changed_for(self, namespace: str, failing: set[str]) -> list[str]:
        """What the version changed whose pods fail, first of all: it is the usual cause, and not every model thinks of looking."""
        if not failing:
            return []
        from backend.harness.undo import describe_template

        try:
            sets = views.as_dict(self._clients()[1].list_namespaced_replica_set(namespace)).get("items") or []
        except Exception:  # noqa: BLE001 - only a hint
            return []
        of: dict[str, list[dict]] = {}
        for rs in sets:
            for o in rs["metadata"].get("ownerReferences") or []:
                if o.get("kind") == "Deployment":
                    of.setdefault(o["name"], []).append(rs)
        out = []
        for name, versions in sorted(of.items()):
            versions = sorted((v for v in versions if views.revision_of(v)), key=lambda v: int(views.revision_of(v)))
            if len(versions) < 2 or versions[-1]["metadata"]["name"] not in failing:
                continue
            new, old = versions[-1], versions[-2]
            words = describe_template(*(T["spec"].get("template") or {} for T in (old, new)))
            ready = (old.get("status") or {}).get("readyReplicas") or 0
            out.append(mask_text(f"CHANGED: the failing pods of {name} run its newest version, revision {views.revision_of(new)} "
                                 f"({_age(new['metadata'].get('creationTimestamp'))} ago), which changed: {', '.join(words)}. "
                                 + (f"{ready} pods of the version before are still ready" if ready else "No pod of the version before runs any more"), random=False))
        return out[:5]

    def _everywhere(self, kind: str, name: str = "") -> dict[str, list[str]]:
        """Such objects by namespace, the cluster's own left out. Empty when that can't be read."""
        try:
            core, apps = self._clients()
            read = {"deployment": getattr(apps, "list_deployment_for_all_namespaces", None),
                    "statefulset": getattr(apps, "list_stateful_set_for_all_namespaces", None),
                    "daemonset": getattr(apps, "list_daemon_set_for_all_namespaces", None),
                    "pod": getattr(core, "list_pod_for_all_namespaces", None),
                    "service": getattr(core, "list_service_for_all_namespaces", None)}.get(kind)
            if read is None:
                return {}
            found = read(field_selector=f"metadata.name={name}") if name else read(limit=500)
            out: dict[str, list[str]] = {}
            for meta in (i["metadata"] for i in views.as_dict(found).get("items") or []):
                if name in ("", meta["name"]) and (name or not meta["namespace"].startswith("kube-")):
                    out.setdefault(meta["namespace"], []).append(meta["name"])
            return out
        except Exception:  # noqa: BLE001 - only a hint: many accounts may read their own namespaces only
            return {}

    def _elsewhere(self, kind: str, name: str, namespace: str = "default") -> tuple[str, str] | None:
        kind = _KINDS.get(kind.lower(), kind.lower())
        where = sorted(ns for ns in self._everywhere(kind, name) if ns != namespace)
        if not where and name != namespace and self._is_namespace(name):
            return f"There is no {kind} {name} in {namespace}.", f"{name} is a namespace: list the {kind}s in it."
        return (f"There is no {kind} {name} in {namespace}.",
                f"It is in: {', '.join(where)}." if where else "Check the name and the namespace.")

    def _is_namespace(self, name: str) -> bool:
        try:
            self._clients()[0].read_namespace(name)
            return True
        except Exception:  # noqa: BLE001 - only a hint
            return False

    def _others(self, kind: str) -> str:
        """Where such objects are, with some of their names: a bare list of namespaces sends the reader to the wrong one."""
        found = sorted(self._everywhere(kind).items(), key=lambda x: (-len(x[1]), x[0]))
        said = [f"{ns} ({', '.join(sorted(names)[:6])}{', …' if len(names) > 6 else ''})" for ns, names in found[:10]]
        return f"; there are some in: {', '.join(said)}" + (", …" if len(found) > 10 else "") if said else ""

    @_explained
    def describe(self, kind: str, name: str, namespace: str = "default") -> str:
        core, apps = self._clients()
        asked = kind
        kind = _KINDS.get(kind.lower(), kind.lower())
        if kind in kinds.KINDS:
            return self._describe_workload(kind, views.as_dict(getattr(apps, kinds.READ[kind])(name, namespace)), namespace)
        if kind == "pod":
            p = views.as_dict(core.read_namespaced_pod(name, namespace))
            status = p.get("status") or {}
            info = {
                "phase": status.get("phase"), "node": (p.get("spec") or {}).get("nodeName"),
                "containers": [{
                    "name": c.get("name"), "ready": c.get("ready"), "restarts": c.get("restartCount") or 0,
                    "state": _state(c.get("state")), "last_state": _state(c.get("lastState")),
                } for c in status.get("containerStatuses") or []],
                "conditions": [views.compact({"type": c.get("type"), "status": c.get("status"),
                                              "message": _why(c) if c.get("status") != "True" else None})
                               for c in status.get("conditions") or []],
            }
        elif kind == "service":
            svc = views.as_dict(core.read_namespaced_service(name, namespace))
            info = views.service_view(svc, self._endpoints(namespace, name))
        elif kind == "configmap":
            return _cap("DETAIL:\n" + _json(views.configmap_view(views.as_dict(
                core.read_namespaced_config_map(name, namespace)))))
        elif kind == "networkpolicy":
            return _cap("DETAIL:\n" + _json(views.policy_view(views.as_dict(
                self._net().read_namespaced_network_policy(name, namespace)))))
        elif kind == "resourcequota":
            return _cap("DETAIL:\n" + _json(views.quota_view(views.as_dict(
                core.read_namespaced_resource_quota(name, namespace)))))
        else:
            return f"unsupported kind '{asked}': use {_DESCRIBABLE}"
        lines = "\n".join(f"- {f}" for f in findings(kind, info))
        return _cap(f"FINDINGS:\n{lines}\n\nDETAIL:\n{_json(info)}")

    def around(self, dep: dict, namespace: str, *, config_values: bool = False, kind: str = "deployment") -> dict:
        """What surrounds a workload (given as API JSON): the Services for it with their endpoints, the ConfigMaps
        it reads and its revision history. A kind that cannot be read is said to be so, never left out."""
        core, apps = self._clients()
        name, labels = dep.get("metadata", {}).get("name", ""), views.template_labels(dep)

        def extra(fn):
            try:
                return fn()
            except Exception:  # noqa: BLE001 - one unreadable kind must not hide the rest
                return UNREAD

        def services() -> list[dict]:
            out = []
            for svc in views.as_dict(core.list_namespaced_service(namespace)).get("items") or []:
                meta, selector = svc.get("metadata") or {}, (svc.get("spec") or {}).get("selector")
                mine = views.selects(selector, labels)
                if mine or (name and meta.get("name") == name):  # the one named for it: a broken selector shows
                    v = views.service_view(svc, self._endpoints(namespace, meta.get("name", "")))
                    out.append(v if mine else {**v, "selects_this": False})
            return out

        def config_maps() -> list[dict]:
            out = []
            for cm in sorted(referenced(dep)[0])[:CONFIG_MAPS]:
                seen = extra(lambda: views.configmap_view(views.as_dict(
                    core.read_namespaced_config_map(cm, namespace)), values=config_values))
                out.append({"name": cm, "state": UNREAD} if seen == UNREAD else seen)
            return out

        history = extra(lambda: views.history_view(dep, views.as_dict(
            apps.list_namespaced_replica_set(namespace)).get("items") or []) if kind == "deployment" else
            views.kept_history_view(dep, views.as_dict(apps.list_namespaced_controller_revision(namespace)).get("items") or []))
        return views.compact({"services": extra(services), "config_maps": config_maps(), "history": history})

    def _describe_workload(self, kind: str, dep: dict, namespace: str) -> str:
        others = self.around(dep, namespace, kind=kind)
        seen = kinds.like_deployment(kind, dep)
        for limit in (views.VALUE_LIMIT, 60, 24):  # long settings are shortened before anything is cut off
            info = {**views.deployment_view(seen, limit=limit), **others}
            lines = "\n".join(f"- {f}" for f in findings("deployment", info))
            text = f"FINDINGS:\n{lines}\n\nDETAIL:\n{_json(info)}"
            if len(text) <= MAX_CHARS:
                break
        return _cap(text)

    @_explained
    def logs(self, pod: str, namespace: str = "default", tail: int = 200, previous: bool = False) -> str:
        core, _ = self._clients()
        try:
            raw = core.read_namespaced_pod_log(pod, namespace, tail_lines=min(max(tail, 1), 1000), previous=previous)
        except Exception as exc:
            if (getattr(exc, "status", None) or 0) < 500:
                raise
            # the API server answers; it is the machine with the pod on it that doesn't, or not for logs
            raise ToolProblem(f"The logs of {namespace}/{pod} can't be read now: the node it runs on does not hand them out. The cluster itself "
                              "answers", "Go on without them: describe_workload, k8s_events and what_changed show the cause of most crashes. "
                                         f"`kubectl -n {namespace} get pod {pod} -o wide` names the node") from exc
        lines = sanitize_log_lines((raw or "").splitlines()[-tail:])
        text = mask_text("\n".join(lines), random=False)
        return _cap(text or "(no log lines)")

    @_explained
    def events(self, namespace: str = "default", name: str | None = None) -> str:
        core, _ = self._clients()
        rows = []
        for e in views.as_dict(core.list_namespaced_event(namespace)).get("items") or []:
            about = e.get("involvedObject") or {}
            if not name or (about.get("name") or "").startswith(name):
                at = event_time(e)
                rows.append((at, f"{_age(at)}  {e.get('type')}  {e.get('reason')}  {about.get('kind')}/{about.get('name')}: "
                                 f"{e.get('message')}"))
        lines = [line for _, line in sorted(rows, key=lambda r: r[0])[-30:]]
        text = mask_text("\n".join(sanitize_log_lines(lines)), random=False)
        return _cap(text or "no events")

    def _prometheus(self):
        from backend.harness.prometheus import PromEndpoint, find_prometheus

        if self.prometheus_url == "":
            return None
        if self.prometheus_url:
            return PromEndpoint(label=self.prometheus_url, url=self.prometheus_url)
        return find_prometheus(self._api or kube.api_client)

    def promql(self, query: str) -> str:
        from backend.harness.prometheus import trouble, why_none

        endpoint = self._prometheus()
        if endpoint is None:
            raise ToolProblem(*why_none(), lasting=True)
        try:
            with endpoint.client() as http:
                body = http.get("/api/v1/query", params={"query": query}).json()
        except Exception as exc:  # noqa: BLE001
            problem, fix = trouble(endpoint) or (f"Prometheus at {endpoint.label} did not answer ({type(exc).__name__}).",
                                                 "Check that it is running, then try again.")
            raise ToolProblem(problem, fix) from exc
        if body.get("status") != "success":
            return f"query failed: {str(body.get('error') or body)[:300]}"
        data = body["data"]
        if data.get("resultType") == "matrix":  # a range (`...[10m]`): summed up the way a person reads a graph
            rows = [f"{json.dumps(s.get('metric', {}), sort_keys=True)}: {_range_summary(s.get('values') or [])}"
                    for s in data.get("result", [])[:50]]
        else:
            rows = [f"{json.dumps(s.get('metric', {}), sort_keys=True)} = {s['value'][1]}"
                    for s in data.get("result", [])[:50]]
        return _cap("\n".join(rows) or "no data")


def _range_summary(points: list) -> str:
    """first, last, min, max, how many points over how long, and the change per minute (first to last)."""
    vals = [(float(t), float(v)) for t, v in points if v not in ("NaN", "+Inf", "-Inf")]
    if not vals:
        return "no data"
    (t0, first), (t1, last) = vals[0], vals[-1]
    span = t1 - t0
    rate = f", {(last - first) / (span / 60):+.3g}/min" if span > 0 else ""
    return (f"first {first:.3g}, last {last:.3g}, min {min(v for _, v in vals):.3g}, max {max(v for _, v in vals):.3g}"
            f" ({len(vals)} points over {span / 60:.0f}m{rate})")


def findings(kind: str, info: dict) -> list[str]:
    """The few facts that matter, in plain words, ahead of the raw JSON (small models read these first)."""
    out: list[str] = []
    if kind == "pod":
        for c in info.get("containers") or []:
            name, restarts = c.get("name"), c.get("restarts") or 0
            waiting = ((c.get("state") or {}).get("waiting") or {}).get("reason")
            last = (c.get("last_state") or {}).get("terminated") or {}
            if waiting:
                out.append(f"container {name} is in {waiting}")
            if last.get("reason"):
                exit_code = f" (exit {last['exit_code']})" if last.get("exit_code") is not None else ""
                out.append(f"container {name} was {last['reason']}{exit_code} and has restarted {restarts} times")
            elif restarts:
                out.append(f"container {name} has restarted {restarts} times")
            if c.get("ready") is False and not waiting:
                out.append(f"container {name} is not ready")
    elif kind == "deployment":
        r = info.get("replicas") or {}
        if (r.get("ready") or 0) < (r.get("desired") or 0):
            out.append(f"only {r.get('ready') or 0} of {r.get('desired')} replicas are ready")
        for c in info.get("containers") or []:
            if not ((c.get("resources") or {}).get("limits") or {}).get("memory"):
                out.append(f"container {c.get('name')} has no memory limit")
        for cond in info.get("conditions") or []:
            if cond.get("status") == "False":
                out.append(f"condition {cond.get('type')} is False ({cond.get('reason')})")
        for svc in info.get("services") if isinstance(info.get("services"), list) else []:
            ends = svc.get("endpoints")
            if svc.get("selects_this") is False:
                out.append(f"service {svc.get('name')} does not select this workload's pods")
            elif isinstance(ends, dict) and not ends.get("ready"):
                out.append(f"service {svc.get('name')} has no ready endpoints")
    return out or ["nothing looks wrong in the spec or status"]


def _json(info: dict) -> str:
    return json.dumps(info, separators=(", ", ": "), default=str)


def _why(condition: dict) -> str | None:
    message = condition.get("message") or condition.get("reason")
    return mask_text(str(message))[:300] if message else None


def _state(state: dict | None) -> dict | None:
    for k in ("running", "waiting", "terminated"):
        if s := (state or {}).get(k):
            return {k: {"reason": s.get("reason"), "exit_code": s.get("exitCode"),
                        "message": mask_text(s.get("message") or "")[:200] or None}}
    return None
