"""A small in-memory cluster that applies patches the way the API server does (enough of it for these tests):
a list body is a JSON patch, a dict body a strategic merge patch; ``dry_run="All"`` checks and changes nothing."""

from __future__ import annotations

import copy
import hashlib
import json


class ApiError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"({status}) {message}")
        self.status = status


def _walk(obj, path: str):
    parts = [p.replace("~1", "/").replace("~0", "~") for p in path.strip("/").split("/")]
    for part in parts[:-1]:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    last = parts[-1]
    return obj, int(last) if isinstance(obj, list) else last


def json_patch(obj: dict, ops: list[dict]) -> dict:
    out = copy.deepcopy(obj)
    for op in ops:
        holder, key = _walk(out, op["path"])
        present = key < len(holder) if isinstance(holder, list) else key in holder
        if op["op"] == "test":
            if (holder[key] if present else None) != op["value"]:  # the server reads what is not there as null
                raise ApiError(422, f"test failed at {op['path']}")
        elif op["op"] == "replace":
            if not present:
                raise ApiError(422, f"nothing to replace at {op['path']}")
            holder[key] = copy.deepcopy(op["value"])
        elif op["op"] == "add":
            if op["value"] is None:
                holder.pop(key, None)
            else:
                holder[key] = copy.deepcopy(op["value"])
        elif op["op"] == "remove":
            if not present:
                raise ApiError(422, f"nothing to remove at {op['path']}")
            del holder[key]
    return out


def merge_patch(obj: dict, patch: dict) -> dict:
    out = copy.deepcopy(obj)
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict):
            out[key] = merge_patch(out.get(key) or {}, value)
        elif key == "ports" and isinstance(value, list) and value and all("port" in v for v in value):
            ports = copy.deepcopy(out.get(key) or [])  # a strategic merge keys a Service's ports by number alone
            for item in value:
                found = next((p for p in ports if p.get("port") == item["port"]), None)
                if found is None:
                    ports.append(copy.deepcopy(item))
                else:
                    found.update(item)
                    for k in [k for k, v in item.items() if v is None]:
                        found.pop(k, None)
            out[key] = ports
        else:
            out[key] = copy.deepcopy(value)
    return out


class Cluster:
    """Objects by (kind, namespace, name). ``core``, ``apps``, ``networking`` and ``discovery`` are the clients."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str, str], dict] = {}
        self.writes: list[tuple[str, str, object]] = []  # (verb kind, name, body) of every real write
        self.dry_runs: list[tuple[str, str, object]] = []
        self.pods: list[dict] = []
        self.log_lines: list[str] = ["starting"]  # what every running pod has printed
        self.events: list[dict] = []
        self.arms_come_up = True
        self.kubelet = False  # True: pods, deployment status and endpoints follow from the deployments
        self.why_broken = default_fault  # (pod spec) -> a waiting reason, or None
        self.tick = None  # (pods) -> None: what time does to them (restarts, a node filling up)
        self.prune = None  # (stored object) -> None: what the API server drops from what it is given
        self.before_write = None  # () -> None: what somebody else does just before the next write lands
        self.admit = None  # (kind, object) -> None, or it raises: the rules, limits and quotas of the cluster
        self.ready_endpoints: dict[tuple[str, str], int] = {}
        self.forbidden: set[str] = set()  # kinds that cannot be read
        self.reject: set[str] = set()  # kinds whose writes the API server refuses
        self.core, self.apps = _Core(self), _Apps(self)
        self.networking, self.discovery, self.batch = _Networking(self), _Discovery(self), _Batch(self)

    def add(self, kind: str, obj: dict) -> dict:
        meta = obj.setdefault("metadata", {})
        meta.setdefault("namespace", "shop")
        meta.setdefault("uid", f"uid-{kind}-{meta['name']}")
        meta.setdefault("resourceVersion", "1")
        self.objects[(kind, meta["namespace"], meta["name"])] = obj
        return obj

    def run_pods(self) -> None:
        """What a kubelet and the Deployment controller would report for what is stored now."""
        if not self.kubelet:
            return
        self.pods = []
        for (kind, ns, name), dep in self.objects.items():
            if kind != "deployment":
                continue
            template = dep["spec"]["template"]
            tag = hashlib.sha256(json.dumps(template, sort_keys=True).encode()).hexdigest()[:8]
            reason = self.why_broken(template["spec"])
            n = dep["spec"].get("replicas", 1)
            for i in range(n):
                self.pods.append(_pod(f"{name}-{tag}-{i}", ns, template, f"{name}-{tag}", reason))
        if self.tick:
            self.tick(self.pods)
        for (kind, ns, name), dep in self.objects.items():
            if kind != "deployment":
                continue
            n = dep["spec"].get("replicas", 1)
            ok = sum(1 for p in self.pods if p["metadata"]["namespace"] == ns
                     and p["metadata"]["ownerReferences"][0]["name"].rsplit("-", 1)[0] == name and _ready(p))
            dep["status"] = {"observedGeneration": dep["metadata"].get("generation", 1), "replicas": n,
                             "updatedReplicas": n, "readyReplicas": ok, "availableReplicas": ok}

    def ready_for(self, namespace: str, service: str) -> int:
        if not self.kubelet:
            return self.ready_endpoints.get((namespace, service), 0)
        self.run_pods()
        selector = self.objects[("service", namespace, service)]["spec"].get("selector") or {}
        return sum(1 for p in self.pods if p["metadata"]["namespace"] == namespace
                   and all(p["metadata"]["labels"].get(k) == v for k, v in selector.items())
                   and _ready(p))

    def get(self, kind: str, name: str, namespace: str = "shop") -> dict:
        if kind in self.forbidden:
            raise ApiError(403, f"cannot read {kind}")
        if kind == "deployment":
            self.run_pods()
        try:
            return copy.deepcopy(self.objects[(kind, namespace, name)])
        except KeyError:
            raise ApiError(404, f"no {kind} {namespace}/{name}") from None

    def list(self, kind: str, namespace: str) -> dict:
        if kind in self.forbidden:
            raise ApiError(403, f"cannot list {kind}")
        return {"items": [copy.deepcopy(o) for (k, ns, _), o in self.objects.items()
                          if k == kind and ns == namespace]}

    def patch(self, kind: str, name: str, namespace: str, body, dry_run=None) -> dict:
        if kind in self.reject:
            raise ApiError(422, f"{kind} is invalid")
        if self.before_write and not dry_run:
            theirs, self.before_write = self.before_write, None
            theirs()
        current = self.get(kind, name, namespace)
        meant = (body.get("metadata") or {}) if isinstance(body, dict) else {}
        for key in ("resourceVersion", "uid"):  # preconditions of a merge patch
            if key in meant and meant[key] != current["metadata"].get(key):
                raise ApiError(409, f"the object has been modified ({key})")
        new = json_patch(current, body) if isinstance(body, list) else merge_patch(current, body)
        if self.prune:
            self.prune(new)
        if dry_run:
            self.dry_runs.append((kind, name, copy.deepcopy(body)))
            return new
        self.writes.append((kind, name, copy.deepcopy(body)))
        self.bump(new)
        self.objects[(kind, namespace, name)] = new
        return copy.deepcopy(new)

    @staticmethod
    def bump(obj: dict) -> None:
        obj["metadata"]["resourceVersion"] = str(int(obj["metadata"].get("resourceVersion") or 0) + 1)

    def edit(self, kind: str, name: str, change, namespace: str = "shop") -> None:
        """Somebody else changes an object."""
        obj = self.objects[(kind, namespace, name)]
        change(obj)
        self.bump(obj)

    def create(self, kind: str, namespace: str, body: dict, dry_run=None) -> dict:
        if self.admit:
            self.admit(kind, body)
        if not dry_run:
            obj = self.add(kind, copy.deepcopy(body))
            if kind == "deployment" and self.arms_come_up:  # a created copy is running at once
                n = obj["spec"].get("replicas", 1)
                obj["status"] = {"observedGeneration": 1, "replicas": n, "updatedReplicas": n, "readyReplicas": n,
                                 "availableReplicas": n}
            self.writes.append((kind, body["metadata"]["name"], "create"))
            return copy.deepcopy(obj)
        return copy.deepcopy(body)

    def delete(self, kind: str, name: str, namespace: str) -> None:
        if self.objects.pop((kind, namespace, name), None) is None:
            raise ApiError(404, "gone")
        self.writes.append((kind, name, "delete"))


def default_fault(pod: dict) -> str | None:
    """An image called "bad" cannot be pulled; a command line saying "crash" crashes."""
    for c in pod.get("containers") or []:
        if "bad" in c.get("image", ""):
            return "ImagePullBackOff"
        if "crash" in [*(c.get("command") or []), *(c.get("args") or [])]:
            return "CrashLoopBackOff"
    return None


def _ready(pod: dict) -> bool:
    statuses = pod["status"].get("containerStatuses") or []
    return bool(statuses) and all(c["ready"] for c in statuses)


def _pod(name: str, ns: str, template: dict, owner: str, reason: str | None) -> dict:
    statuses = []
    for c in template["spec"].get("containers") or []:
        status = {"name": c["name"], "ready": reason is None, "restartCount": 0, "state": {"running": {}}}
        if reason:
            status["state"] = {"waiting": {"reason": reason}}
        if reason == "CrashLoopBackOff":
            status["restartCount"] = 5
            status["lastState"] = {"terminated": {"reason": "Error", "exitCode": 1}}
        statuses.append(status)
    return {"metadata": {"name": name, "namespace": ns, "labels": dict(template["metadata"]["labels"]),
                         "ownerReferences": [{"kind": "ReplicaSet", "name": owner}]},
            "spec": copy.deepcopy(template["spec"]),
            "status": {"phase": "Running" if reason is None else "Pending", "containerStatuses": statuses}}


class _Client:
    def __init__(self, cluster: Cluster) -> None:
        self.c = cluster


class _Apps(_Client):
    def read_namespaced_deployment(self, name, ns):
        return self.c.get("deployment", name, ns)

    def read_namespaced_deployment_status(self, name, ns):
        return self.c.get("deployment", name, ns)

    def list_namespaced_deployment(self, ns):
        return self.c.list("deployment", ns)

    def patch_namespaced_deployment(self, name, ns, body, dry_run=None):
        return self.c.patch("deployment", name, ns, body, dry_run)

    def patch_namespaced_deployment_scale(self, name, ns, body, dry_run=None):
        return self.c.patch("deployment", name, ns, body, dry_run)

    def create_namespaced_deployment(self, ns, body, dry_run=None):
        return self.c.create("deployment", ns, body, dry_run)

    def delete_namespaced_deployment(self, name, ns, propagation_policy=None):
        self.c.delete("deployment", name, ns)

    def list_namespaced_replica_set(self, ns):
        return self.c.list("replicaset", ns)

    def list_namespaced_stateful_set(self, ns):
        return self.c.list("statefulset", ns)

    def list_namespaced_daemon_set(self, ns):
        return self.c.list("daemonset", ns)


class _Batch(_Client):
    def list_namespaced_cron_job(self, ns):
        return self.c.list("cronjob", ns)

    def create_namespaced_job(self, ns, body, dry_run=None):
        self.c.create("job", ns, body, dry_run)
        return copy.deepcopy(self.c.objects[("job", ns, body["metadata"]["name"])])

    def delete_namespaced_job(self, name, ns, propagation_policy=None):
        self.c.delete("job", name, ns)


class _Core(_Client):
    def create_namespaced_pod(self, ns, body, dry_run=None):
        assert dry_run == "All", "nothing here ever makes a pod for real"
        if self.c.admit:
            self.c.admit("pod", body)
        self.c.dry_runs.append(("create pod", body["metadata"].get("generateName"), body))
        return copy.deepcopy(body)

    def list_namespaced_service(self, ns):
        return self.c.list("service", ns)

    def read_namespaced_service(self, name, ns):
        return self.c.get("service", name, ns)

    def patch_namespaced_service(self, name, ns, body, dry_run=None):
        return self.c.patch("service", name, ns, body, dry_run)

    def read_namespaced_config_map(self, name, ns):
        return self.c.get("configmap", name, ns)

    def list_namespaced_config_map(self, ns):
        return self.c.list("configmap", ns)

    def patch_namespaced_config_map(self, name, ns, body, dry_run=None):
        return self.c.patch("configmap", name, ns, body, dry_run)

    def read_namespaced_resource_quota(self, name, ns):
        return self.c.get("resourcequota", name, ns)

    def list_namespaced_resource_quota(self, ns):
        return self.c.list("resourcequota", ns)

    def patch_namespaced_resource_quota(self, name, ns, body, dry_run=None):
        return self.c.patch("resourcequota", name, ns, body, dry_run)

    def read_namespaced_pod_log(self, name, ns, container=None, tail_lines=None, previous=False):
        self.c.run_pods()
        if not any(p["metadata"]["name"] == name for p in self.c.pods):
            raise ApiError(404, "no such pod")  # a deleted copy takes its logs with it
        return "\n".join(self.c.log_lines[-(tail_lines or len(self.c.log_lines)):])

    def list_namespaced_event(self, ns):
        return {"items": [_event(e) for e in self.c.events]}

    def list_namespaced_pod(self, ns, label_selector=None):
        if "pod" in self.c.forbidden:
            raise ApiError(403, "cannot list pods")
        self.c.run_pods()
        wanted = dict(p.split("=", 1) for p in (label_selector or "").split(",") if p)
        return {"items": [copy.deepcopy(p) for p in self.c.pods if p["metadata"].get("namespace", "shop") == ns
                          and all(p["metadata"].get("labels", {}).get(k) == v for k, v in wanted.items())]}


def _event(e: dict) -> dict:
    return copy.deepcopy(e)


class _Networking(_Client):
    def read_namespaced_network_policy(self, name, ns):
        return self.c.get("networkpolicy", name, ns)

    def list_namespaced_network_policy(self, ns):
        return self.c.list("networkpolicy", ns)

    def patch_namespaced_network_policy(self, name, ns, body, dry_run=None):
        return self.c.patch("networkpolicy", name, ns, body, dry_run)


class _Discovery(_Client):
    def list_namespaced_endpoint_slice(self, ns, label_selector=""):
        if "endpointslice" in self.c.forbidden:
            raise ApiError(403, "cannot list endpointslices")
        service = label_selector.rsplit("=", 1)[-1]
        n = self.c.ready_for(ns, service)
        return {"items": [{"endpoints": [{"conditions": {"ready": True}} for _ in range(n)]}]}


def deployment(name="checkout", *, image="shop/checkout:2.0", revision="3", env=None, replicas=2, labels=None,
               **pod) -> dict:
    labels = labels or {"app": name}
    return {
        "metadata": {"name": name, "namespace": "shop", "generation": 1,
                     "annotations": {"deployment.kubernetes.io/revision": revision}},
        "spec": {"replicas": replicas, "selector": {"matchLabels": dict(labels)},
                 "template": {"metadata": {"labels": dict(labels)}, "spec": {
                     "containers": [{"name": "app", "image": image, "ports": [{"containerPort": 8080}],
                                     **({"env": env} if env is not None else {})}], **pod}}},
        "status": {"observedGeneration": 1, "replicas": replicas, "updatedReplicas": replicas,
                   "readyReplicas": replicas, "availableReplicas": replicas},
    }


def replica_set(dep: dict, revision: str, *, image: str | None = None, **pod) -> dict:
    template = copy.deepcopy(dep["spec"]["template"])
    template["metadata"]["labels"]["pod-template-hash"] = f"h{revision}"
    if image:
        template["spec"]["containers"][0]["image"] = image
    template["spec"].update(pod)
    name = dep["metadata"]["name"]
    return {"metadata": {"name": f"{name}-h{revision}", "namespace": dep["metadata"].get("namespace", "shop"),
                         "annotations": {"deployment.kubernetes.io/revision": revision},
                         "ownerReferences": [{"kind": "Deployment", "name": name,
                                              "uid": dep["metadata"].get("uid")}]},
            "spec": {"replicas": 0, "template": template}}


def shop(*, previous_image="shop/checkout:1.9", **dep_args) -> Cluster:
    """A checkout Deployment at revision 3, its earlier revisions and the Service that routes to it."""
    cluster = Cluster()
    dep = cluster.add("deployment", deployment(**dep_args))
    cluster.add("replicaset", replica_set(dep, "3"))
    cluster.add("replicaset", replica_set(dep, "2", image=previous_image))
    cluster.add("replicaset", replica_set(dep, "1", image="shop/checkout:1.0"))
    cluster.add("service", {"metadata": {"name": "checkout"},
                            "spec": {"selector": {"app": "checkout"}, "ports": [{"port": 80, "targetPort": 8080}]}})
    cluster.ready_endpoints[("shop", "checkout")] = 2
    return cluster
