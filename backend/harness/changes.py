"""The changes beyond one container: how each is read from the cluster, snapshotted, applied and undone.

Every function here is used by ``K8sDeploymentExecutor``. The rules are the same for all of them: the cluster is
read first, what cannot be read or restored is refused, and the write checks that nothing moved since the snapshot.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import math
import re

from . import kinds
from .container_patch import apply_container_patch, apply_scheduling
from .checks.base import selects as label_match
from .contract import Action, ActionKind
from .masking import error_words, mask_args, mask_config, mask_text, mask_value
from .sandboxes import referenced
from .views import (as_dict, container_view, kept_revisions, revision_of, revisions, selects, template_differences,
                    template_labels)

HASH_LABEL = "pod-template-hash"


class Unsafe(RuntimeError):
    """The change cannot be made safely; the message says why."""


def plain_template(template: dict) -> dict:
    """A pod template as the Deployment holds it: without the hash label a ReplicaSet adds."""
    out = copy.deepcopy(template or {})
    ((out.get("metadata") or {}).get("labels") or {}).pop(HASH_LABEL, None)
    return out


# ── command / args / probes, scheduling and rollout strategy ─────────────────

def _fields(action: Action) -> list[str]:
    """The paths under ``spec`` that a scheduling or strategy change writes."""
    if action.scheduling is not None:
        changed = {"nodeSelector": bool(action.scheduling.node_selector),
                   "tolerations": action.scheduling.tolerations is not None,
                   "affinity": action.scheduling.affinity is not None}
        return [f"template/spec/{name}" for name, yes in changed.items() if yes]
    return ["strategy"]


def _at(spec: dict, path: str):
    for part in path.split("/"):
        spec = (spec or {}).get(part)
    return spec


def _new_values(action: Action, spec: dict) -> dict:
    if action.strategy is not None:
        return {"strategy": action.strategy.spec()}
    pod = apply_scheduling((spec.get("template") or {}).get("spec") or {}, action.scheduling)
    return {path: pod.get(path.rsplit("/", 1)[-1]) for path in _fields(action)}


async def snapshot_fields(ex, action: Action) -> dict:
    if action.strategy is not None and kinds.split(action.target)[0] != kinds.DEPLOYMENT:
        raise Unsafe(f"how a {kinds.noun(action.target)} replaces its pods can't be changed through Sniffdog, only how a "
                     "Deployment does")
    dep = await read_deployment(ex, action)
    spec = dep.get("spec") or {}
    return {"uid": (dep.get("metadata") or {}).get("uid"), "replicas": spec.get("replicas"),
            "was": {path: copy.deepcopy(_at(spec, path)) for path in _fields(action)},
            "becomes": _new_values(action, spec)}


def fields_patch(snap: dict, values: dict) -> list[dict]:
    """A JSON patch writing exactly these paths of the very same Deployment (``add`` with null removes)."""
    return [{"op": "test", "path": "/metadata/uid", "value": snap["uid"]},
            *({"op": "add", "path": f"/spec/{path}", "value": value} for path, value in values.items())]


def apply_to_template(template: dict, action: Action) -> dict:
    """The pod template of a copy that runs the change."""
    out = copy.deepcopy(template)
    if action.container_patch is not None:
        out["spec"] = apply_container_patch(out["spec"], action.container_patch)
    if action.scheduling is not None:
        out["spec"] = apply_scheduling(out["spec"], action.scheduling)
    return out


def _shown(value) -> str:
    return "nothing" if value in (None, [], {}) else json.dumps(value, sort_keys=True, default=str)


async def describe_replaced(ex, action: Action) -> str:
    """What a change writes over, masked: the person approving sees both sides."""
    if action.container_patch is not None:
        patch = action.container_patch
        spec = (await read_deployment(ex, action)).get("spec") or {}
        pod = (spec.get("template") or {}).get("spec") or {}
        c = next((c for c in pod.get("containers") or [] if c.get("name") == patch.container), None)
        if c is None:
            names = ", ".join(x.get("name", "?") for x in pod.get("containers") or [])
            raise Unsafe(f"no container '{patch.container}' in this workload; it has: {names}")
        seen = container_view(c)
        said = [f"{part} {_shown(seen.get(part))}" for part in ("command", "args") if getattr(patch, part) is not None]
        said += [f"{name} probe {_shown(seen.get(f'{name}_probe'))}" for name in patch.probes]
    else:
        snap = await snapshot_fields(ex, action)
        said = [f"{path.rsplit('/', 1)[-1]} {_shown(was)}" for path, was in snap["was"].items()]
    return "replaces " + "; ".join(said)


# ── where a change stands: untouched, written, or changed by somebody else ────

AS_BEFORE, WRITTEN, OTHERS = "as_before", "written", "others"

_QUANTITY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(m|k|M|G|T|Ki|Mi|Gi|Ti)?$")
_UNITS = {None: 1, "m": 0.001, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30,
          "Ti": 2**40}


def quantity(value) -> float | None:
    m = _QUANTITY.match(str(value))
    return float(m.group(1)) * _UNITS[m.group(2)] if m else None


# what the API server fills into an object that did not say: only these values may appear beside what was written
_DEFAULTS = {"periodSeconds": (10,), "successThreshold": (1,), "failureThreshold": (3,), "timeoutSeconds": (1,),
             "scheme": ("HTTP",), "protocol": ("TCP",), "maxSurge": ("25%",), "maxUnavailable": ("25%",),
             "terminationMessagePath": ("/dev/termination-log",), "terminationMessagePolicy": ("File",),
             "imagePullPolicy": ("Always", "IfNotPresent"), "restartPolicy": ("Always",),
             "dnsPolicy": ("ClusterFirst",), "schedulerName": ("default-scheduler",),
             "terminationGracePeriodSeconds": (30,), "defaultMode": (420,), "service": ("",),  # a gRPC probe
             "rollingUpdate": ({"maxSurge": "25%", "maxUnavailable": "25%"},)}


def matches(now, written) -> bool:
    """Whether ``now`` is what was written, allowing for what the server does to it: defaults it fills in, empty
    values it drops and quantities it rewrites ("2048Mi" comes back as "2Gi"). Anything else beside it is somebody
    else's."""
    if isinstance(written, dict):
        return (isinstance(now, dict) and all(matches(now.get(k), v) for k, v in written.items())
                and all(v in (None, {}, []) or v in _DEFAULTS.get(k, ()) for k, v in now.items() if k not in written))
    if isinstance(written, list):
        return isinstance(now, list) and len(now) == len(written) and all(map(matches, now, written))
    if now == written or (now is None and written == ""):
        return True
    a, b = quantity(now), quantity(written)
    return isinstance(now, str) and a is not None and b is not None and math.isclose(a, b)


def guarded(action: Action) -> bool:
    """Whether the change is checked against the cluster before it is written and before it is undone: everything that
    can be undone is."""
    return (action.kind in (ActionKind.ROLLBACK_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT)
            or action.scheduling is not None or action.strategy is not None or action.object_patch is not None
            or action.container_patch is not None)


def what(action: Action) -> str:
    if action.kind is ActionKind.SCALE_DEPLOYMENT:
        return "the replica count"
    if action.kind is ActionKind.PATCH_MEMORY_LIMIT:
        return "the memory limit"
    if action.object_patch is not None:
        return f"{action.kind.value.removeprefix('patch_')} {action.namespace}/{action.object_patch.name}"
    if action.container_patch is not None:
        return f"container {action.container_patch.container}"
    part = {ActionKind.ROLLBACK_DEPLOYMENT: "pod template", ActionKind.PATCH_SCHEDULING: "scheduling",
            ActionKind.PATCH_STRATEGY: "rollout strategy"}[action.kind]
    return f"the {kinds.noun(action.target)}'s {part}"


def _container(pod_spec: dict, name: str) -> dict | None:
    return next((c for c in pod_spec.get("containers") or [] if c.get("name") == name), None)


def _part(action: Action, snap: dict, obj: dict):
    """The piece of an object this change writes, as that object holds it."""
    if action.object_patch is not None:
        return _object_now(action, obj)
    spec = obj.get("spec") or {}
    if action.kind is ActionKind.SCALE_DEPLOYMENT:
        return spec.get("replicas")
    if action.kind is ActionKind.PATCH_MEMORY_LIMIT:
        return _memory_limit(action, snap, spec)
    if action.kind is ActionKind.ROLLBACK_DEPLOYMENT:
        return plain_template(spec.get("template") or {})
    if action.container_patch is not None:
        return _container((spec.get("template") or {}).get("spec") or {}, action.container_patch.container)
    return {path: copy.deepcopy(_at(spec, path)) for path in snap["was"]}


def _memory_container(action: Action, snap: dict) -> str | None:
    return action.params.get("container") or next(iter(snap.get("memory_limits") or {}), None)


def _memory_limit(action: Action, snap: dict, spec: dict):
    c = _container((spec.get("template") or {}).get("spec") or {}, _memory_container(action, snap)) or {}
    return ((c.get("resources") or {}).get("limits") or {}).get("memory")


def edited_elsewhere(action: Action, snap: dict, obj: dict) -> str | None:
    """For a memory raise: why the rest of its container is no longer what was read. A raise is not written into a
    container somebody has changed since; an undo of the raise only takes the limit back."""
    if action.kind is not ActionKind.PATCH_MEMORY_LIMIT or "pod_spec" not in snap:
        return None
    name = _memory_container(action, snap)

    def rest(pod_spec: dict) -> dict:
        c = copy.deepcopy(_container(pod_spec, name) or {})
        ((c.get("resources") or {}).get("limits") or {}).pop("memory", None)
        return c

    pod = (((obj.get("spec") or {}).get("template") or {}).get("spec") or {})
    return None if rest(pod) == rest(snap["pod_spec"]) else "the container was changed by someone else since"


def note_stored(action: Action, snap: dict, key: str, obj) -> None:
    """Keep what the server returned for a write. It drops empty values and fields it does not know, so what was sent
    is not always what is there, and an undo must still recognise its own change."""
    if not guarded(action) or obj is None:
        return
    try:
        snap[key] = json.loads(json.dumps(_part(action, snap, as_dict(obj)), default=str))
    except Exception:  # noqa: BLE001 - without it the undo compares against what was sent, and refuses when unsure
        snap.pop(key, None)


def _stored(snap: dict) -> list:
    return [snap[key] for key in ("written", "expected") if key in snap]


async def read_target(ex, action: Action) -> dict:
    """The object a change writes, as it is now."""
    return await (_read_object(ex, action) if action.object_patch is not None else read_deployment(ex, action))


def replaced_by_another(action: Action, snap: dict, obj: dict) -> str | None:
    """Why what is there now can't be compared with the snapshot at all, or None."""
    if snap.get("uid") and (obj.get("metadata") or {}).get("uid") != snap["uid"]:
        return f"{what(action)} was made again since (a different object under the same name)"
    if action.container_patch is not None:
        pod = (((obj.get("spec") or {}).get("template") or {}).get("spec") or {})
        had = [c.get("name") for c in snap["pod_spec"].get("containers") or []]
        now = [c.get("name") for c in pod.get("containers") or []]
        name = action.container_patch.container
        if name not in now or now.index(name) != had.index(name):
            return f"containers were added or moved in the {kinds.noun(action.target)} since"
    return None


async def stands(ex, action: Action, snap: dict, obj: dict | None = None) -> str:
    """AS_BEFORE, WRITTEN (this change is there) or OTHERS (somebody else's: neither write nor undo over it)."""
    obj = await read_target(ex, action) if obj is None else obj
    if replaced_by_another(action, snap, obj):
        return OTHERS
    if action.object_patch is not None:
        return _object_stands(action, snap, obj)
    spec = obj.get("spec") or {}
    if action.kind is ActionKind.SCALE_DEPLOYMENT:
        now = spec.get("replicas")
        if now == snap["replicas"]:
            return AS_BEFORE
        return WRITTEN if now == snap.get("to") or now in _stored(snap) else OTHERS
    if action.kind is ActionKind.PATCH_MEMORY_LIMIT:
        was = (snap.get("memory_limits") or {}).get(_memory_container(action, snap))
        now = _memory_limit(action, snap, spec)
        if now == was or (was and matches(now, was)):
            return AS_BEFORE
        ours = now is not None and now in _stored(snap)  # as the server said it keeps it
        return WRITTEN if ours or (snap.get("to") and matches(now, snap["to"])) else OTHERS
    if action.kind is ActionKind.ROLLBACK_DEPLOYMENT:
        now = plain_template(spec.get("template") or {})
        if now == plain_template(snap["template"]):
            return AS_BEFORE
        return WRITTEN if now in _stored(snap) or matches(now, snap["to_template"]) else OTHERS
    if action.container_patch is not None:
        name = action.container_patch.container
        now = _container((spec.get("template") or {}).get("spec") or {}, name)
        if now == _container(snap["pod_spec"], name):
            return AS_BEFORE
        becomes = _container(apply_container_patch(snap["pod_spec"], action.container_patch), name)
        return WRITTEN if now in _stored(snap) or matches(now, becomes) else OTHERS
    states = set()
    for path, was in snap["was"].items():
        now = _at(spec, path)
        ours = any(now == seen.get(path) for seen in _stored(snap)) or matches(now, snap["becomes"][path])
        states.add(AS_BEFORE if now == was else WRITTEN if ours else OTHERS)
    return OTHERS if OTHERS in states else WRITTEN if WRITTEN in states else AS_BEFORE


# ── objects beside the Deployment: Service, ConfigMap, NetworkPolicy, ResourceQuota ──

MANAGED_BY = "app.kubernetes.io/managed-by"
QUOTA_MAX_FACTOR = 2  # a quota is a deliberate ceiling: one change at most doubles it
_READERS = {"service": ("_core", "read_namespaced_service"), "configmap": ("_core", "read_namespaced_config_map"),
            "resourcequota": ("_core", "read_namespaced_resource_quota"),
            "networkpolicy": ("_networking", "read_namespaced_network_policy")}


def _object_kind(action: Action) -> str:
    return {ActionKind.PATCH_SERVICE: "service", ActionKind.PATCH_CONFIGMAP: "configmap",
            ActionKind.PATCH_NETWORKPOLICY: "networkpolicy", ActionKind.PATCH_QUOTA: "resourcequota"}[action.kind]


async def _read_object(ex, action: Action) -> dict:
    kind, name = _object_kind(action), action.object_patch.name
    client, method = _READERS[kind]
    try:
        obj = as_dict(await ex._call(getattr(getattr(ex, client), method), name, action.namespace))
    except Exception as exc:
        raise Unsafe(f"cannot read {kind} {action.namespace}/{name}: {error_words(exc)}") from None
    labels = (obj.get("metadata") or {}).get("labels") or {}
    if labels.get(MANAGED_BY) == "sniffdog" or name == "kube-root-ca.crt":
        raise Unsafe(f"{kind} {name} is not one to change")
    return obj


async def _neighbours(ex, action: Action) -> list[tuple[str, dict, dict]]:
    """(name, pod labels, pod template) of everything else in the namespace that runs pods. What cannot be listed
    makes the answer unknown, and unknown is refused."""
    out, ns = [], action.namespace
    if ex._batch is None:
        raise Unsafe(f"cannot tell what else in {ns} this would reach: CronJobs cannot be listed")
    try:
        for w in as_dict(await ex._call(ex._batch.list_namespaced_cron_job, ns)).get("items") or []:
            template = (((w.get("spec") or {}).get("jobTemplate") or {}).get("spec") or {}).get("template") or {}
            out.append((f"cronjob {(w.get('metadata') or {}).get('name')}",
                        (template.get("metadata") or {}).get("labels") or {}, template))
        for kind, method in (("deployment", "list_namespaced_deployment"),
                             ("statefulset", "list_namespaced_stateful_set"),
                             ("daemonset", "list_namespaced_daemon_set")):
            for w in as_dict(await ex._call(getattr(ex._apps, method), ns)).get("items") or []:
                name = (w.get("metadata") or {}).get("name")
                if kinds.target(kind, name) != action.target:
                    template = (w.get("spec") or {}).get("template") or {}
                    out.append((f"{kind} {name}", (template.get("metadata") or {}).get("labels") or {}, template))
        mine, (kind, plain) = template_labels(await read_deployment(ex, action)), kinds.split(action.target)
        for p in as_dict(await ex._call(ex._core.list_namespaced_pod, ns)).get("items") or []:
            meta = p.get("metadata") or {}
            labels = meta.get("labels") or {}
            if any(k.startswith("sniffdog.io/") for k in labels):
                continue
            owner = next((o for o in meta.get("ownerReferences") or []), {})
            own = (owner.get("kind") == "ReplicaSet" and str(owner.get("name", "")).rsplit("-", 1)[0] == plain
                   if kind == kinds.DEPLOYMENT else (owner.get("kind"), owner.get("name")) == (kinds.KINDS[kind], plain))
            if not (own or (not owner and all(labels.get(k) == v for k, v in mine.items()))):
                out.append((f"pod {meta.get('name')}", labels, {"spec": p.get("spec") or {}}))
    except Unsafe:
        raise
    except Exception as exc:
        raise Unsafe(f"cannot tell what else in {ns} this would reach: {error_words(exc)}") from None
    return out


def _named(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _protocol(port: dict) -> str:
    return port.get("protocol") or "TCP"


def _shares_a_number(ports: list[dict]) -> bool:
    numbers = [p.get("port") for p in ports]
    return len(numbers) != len(set(numbers))


async def _check_service(ex, action: Action, svc: dict) -> tuple[dict, dict]:
    patch, spec = action.service, svc.get("spec") or {}
    if spec.get("type") == "ExternalName":
        raise Unsafe("an ExternalName Service has no pods to select")
    dep = await read_deployment(ex, action)
    labels, others = template_labels(dep), await _neighbours(ex, action)
    now = spec.get("selector") or {}
    selector = patch.selector if patch.selector is not None else now
    if not selects(selector, labels):
        if patch.selector is None:
            raise Unsafe(f"service {patch.name} is not this workload's: its selector does not match its pods")
        raise Unsafe(f"with that selector the service would no longer serve {action.target}'s pods")
    dropped = [n for n, their, _ in others if selects(now, their) and not selects(selector, their)]
    if dropped:
        raise Unsafe(f"it would stop serving {_named(dropped)}, which the service serves now: a person changes that")
    reached = [n for n, their, _ in others if selects(selector, their)
               and (patch.ports or not selects(now, their))]
    if reached:
        raise Unsafe(f"it would also reach {_named(reached)}, which Sniffdog does not watch: a person changes that")
    was, becomes = {}, {}
    if patch.selector is not None:
        was["selector"], becomes["selector"] = dict(now), dict(patch.selector)
    if patch.ports:
        declared = {p.get("name") for c in (dep["spec"]["template"]["spec"].get("containers") or [])
                    for p in c.get("ports") or []}
        was["ports"], becomes["ports"] = [], []
        chosen: set[int] = set()
        for target in patch.ports:
            found = [(i, p) for i, p in enumerate(spec.get("ports") or []) if p.get("port") == target.port
                     and (target.protocol is None or _protocol(p) == target.protocol)]
            if not found:
                raise Unsafe(f"service {patch.name} has no port {target.port}"
                             + (f" for {target.protocol}" if target.protocol else ""))
            if len(found) > 1:
                raise Unsafe(f"port {target.port} of service {patch.name} is there for "
                             f"{' and '.join(_protocol(p) for _, p in found)}: say which protocol")
            at, old = found[0]
            if at in chosen:
                raise Unsafe(f"port {target.port} of service {patch.name} is named twice")
            chosen.add(at)
            if isinstance(target.target_port, str) and target.target_port not in declared:
                raise Unsafe(f"no container of {action.target} declares a port named '{target.target_port}'")
            base = {"port": target.port, **({"protocol": old["protocol"]} if old.get("protocol") else {})}
            was["ports"].append({**base, "targetPort": old.get("targetPort")})
            becomes["ports"].append({**base, "targetPort": target.target_port})
    return was, becomes


async def _check_configmap(ex, action: Action, cm: dict) -> tuple[dict, dict]:
    patch = action.configmap
    if cm.get("immutable"):
        raise Unsafe(f"configmap {patch.name} is immutable")
    if set(patch.data) & set(cm.get("binaryData") or {}):
        raise Unsafe("binary entries are not changed through Sniffdog")
    dep = await read_deployment(ex, action)
    if patch.name not in referenced(dep)[0]:
        raise Unsafe(f"deployment {action.target} does not read configmap {patch.name}")
    readers = [n for n, _, template in await _neighbours(ex, action)
               if patch.name in referenced({"spec": {"template": template}})[0]]
    if readers:
        raise Unsafe(f"{_named(readers)} also reads configmap {patch.name}, and Sniffdog would not be watching: "
                     "a person changes that")
    data = cm.get("data") or {}
    return ({"data": {k: data.get(k) for k in patch.data}}, {"data": dict(patch.data)})


def reads_as_settings(dep: dict, configmap: str) -> bool:
    """Whether the pods only see a change to this ConfigMap after a restart: env, envFrom or a subPath mount."""
    pod = dep["spec"]["template"]["spec"]
    volumes = {v.get("name") for v in pod.get("volumes") or [] if (v.get("configMap") or {}).get("name") == configmap}
    for c in _containers(pod):
        if any((f.get("configMapRef") or {}).get("name") == configmap for f in c.get("envFrom") or []):
            return True
        if any(((e.get("valueFrom") or {}).get("configMapKeyRef") or {}).get("name") == configmap
               for e in c.get("env") or []):
            return True
        if any(m.get("name") in volumes and m.get("subPath") for m in c.get("volumeMounts") or []):
            return True
    return False


async def _check_policy(ex, action: Action, policy: dict) -> tuple[dict, dict]:
    patch, spec = action.network_policy, policy.get("spec") or {}
    selector = spec.get("podSelector") or {}
    labels = template_labels(await read_deployment(ex, action))
    if selector and not label_match(selector, labels):
        raise Unsafe(f"policy {patch.name} does not select {action.target}'s pods")
    reached = [n for n, their, _ in await _neighbours(ex, action) if not selector or label_match(selector, their)]
    if reached:
        raise Unsafe(f"policy {patch.name} also selects {_named(reached)}, which Sniffdog does not watch: a person "
                     "changes that")
    types = spec.get("policyTypes") or ["Ingress", *(["Egress"] if spec.get("egress") else [])]
    becomes = patch.spec_values()
    for direction in becomes:
        if direction.capitalize() not in types:
            raise Unsafe(f"policy {patch.name} has no {direction.capitalize()} type, so those rules would change what "
                         "it blocks: a person changes that")
    return ({k: copy.deepcopy(spec.get(k)) for k in becomes}, becomes)


async def _check_quota(ex, action: Action, quota_obj: dict) -> tuple[dict, dict]:
    patch, hard = action.quota, (quota_obj.get("spec") or {}).get("hard") or {}
    for key, value in patch.hard.items():
        if key not in hard:
            raise Unsafe(f"quota {patch.name} has no limit on {key}")
        old, new = quantity(hard[key]), quantity(value)
        if old is None or new is None or new <= old:
            raise Unsafe(f"a quota is only raised here: {key} is {hard[key]} and {value} is not more")
        if new > old * QUOTA_MAX_FACTOR:
            raise Unsafe(f"{key} {hard[key]} to {value} is more than double: a person makes a jump that large")
    return ({"hard": {k: hard[k] for k in patch.hard}}, {"hard": dict(patch.hard)})


_CHECKS = {"service": _check_service, "configmap": _check_configmap, "networkpolicy": _check_policy,
           "resourcequota": _check_quota}


async def snapshot_object(ex, action: Action) -> dict:
    obj = await _read_object(ex, action)
    was, becomes = await _CHECKS[_object_kind(action)](ex, action, obj)
    snap = {"uid": (obj.get("metadata") or {}).get("uid"), "was": was, "becomes": becomes}
    if action.service is not None and action.service.ports:
        ports = (obj.get("spec") or {}).get("ports") or []
        if _shares_a_number(ports):  # a merge finds a port by its number alone: written by position instead
            snap["at"] = [next(i for i, p in enumerate(ports)
                               if (p.get("port"), _protocol(p)) == (w["port"], _protocol(w))) for w in was["ports"]]
    if action.configmap is not None:
        restart = action.configmap.restart
        snap["restart"] = reads_as_settings(await read_deployment(ex, action), action.configmap.name) \
            if restart is None else restart
    return snap


def object_writes(action: Action, snap: dict, side: str) -> list[tuple[str, str, dict]]:
    """The merge patches that put ``snap[side]`` ("becomes" to apply, "was" to undo) in place."""
    kind, values = _object_kind(action), copy.deepcopy(snap[side])
    other = snap["was" if side == "becomes" else "becomes"]
    if kind == "configmap":
        body = {"data": values["data"]}
    elif "at" in snap:
        body = [{"op": "test", "path": "/metadata/uid", "value": snap["uid"]}] if snap.get("uid") else []
        for at, port in zip(snap["at"], values.get("ports") or []):
            body.append({"op": "test", "path": f"/spec/ports/{at}/port", "value": port["port"]})
            if port.get("protocol"):
                body.append({"op": "test", "path": f"/spec/ports/{at}/protocol", "value": port["protocol"]})
            body.append({"op": "add", "path": f"/spec/ports/{at}/targetPort", "value": port["targetPort"]})
        if "selector" in values:
            body.append({"op": "add", "path": "/spec/selector", "value": values["selector"]})
    else:
        if "selector" in values:  # a map is merged: keys only the other side has are removed
            values["selector"] = {**{k: None for k in other["selector"]}, **values["selector"]}
        body = {"spec": values}
    out = [(kind, action.object_patch.name, body)]
    if snap.get("restart"):
        # the side is part of the value: an undo in the same clock tick must still restart the pods
        stamp = f"{_dt.datetime.now(_dt.timezone.utc).isoformat()} {side}"
        out.append(("deployment", action.target,
                    {"spec": {"template": {"metadata": {"annotations": {"sniffdog.ai/restartedAt": stamp}}}}}))
    return out


def ports_moved(snap: dict, obj: dict) -> bool:
    """Whether the ports written by position (they share a number) are no longer where this change found them."""
    ports = (obj.get("spec") or {}).get("ports") or []
    return any(at >= len(ports) or (ports[at].get("port"), _protocol(ports[at])) != (w["port"], _protocol(w))
               for at, w in zip(snap.get("at") or [], (snap.get("was") or {}).get("ports") or []))


def _object_now(action: Action, obj: dict) -> dict:
    return obj.get("data") or {} if _object_kind(action) == "configmap" else obj.get("spec") or {}


def _object_stands(action: Action, snap: dict, obj: dict) -> str:
    kind = _object_kind(action)
    now = _object_now(action, obj)

    def same(side: dict) -> bool:
        if kind == "configmap":
            return all(now.get(k) == v for k, v in side["data"].items())
        if kind == "resourcequota":
            return all(matches((now.get("hard") or {}).get(k), v) for k, v in side["hard"].items())
        if kind == "networkpolicy":
            return all(matches(now.get(k) or [], v or []) for k, v in side.items())
        ports = {(p.get("port"), _protocol(p)): p.get("targetPort") for p in now.get("ports") or []}
        return (("selector" not in side or (now.get("selector") or {}) == side["selector"])
                and all(p["targetPort"] is None or ports.get((p["port"], _protocol(p))) == p["targetPort"]
                        for p in side.get("ports") or []))

    def as_stored(seen: dict) -> bool:  # what the server said it kept, for the entries this change wrote
        if kind in ("configmap", "resourcequota"):
            key = "data" if kind == "configmap" else "hard"
            mine, theirs = (now, seen) if kind == "configmap" else (now.get(key) or {}, seen.get(key) or {})
            return all(mine.get(k) == theirs.get(k) for k in snap["becomes"][key])
        return all(now.get(k) == seen.get(k) for k in snap["becomes"])

    if same(snap["was"]):
        return AS_BEFORE
    return WRITTEN if any(map(as_stored, _stored(snap))) or same(snap["becomes"]) else OTHERS


async def prepare_object(ex, action: Action) -> Action:
    """Checked against the cluster and described with what it replaces (masked)."""
    snap = await snapshot_object(ex, action)
    was = snap["was"]
    if action.configmap is not None:
        said = "; ".join(f"{k}={'(not set)' if v is None else mask_config(k, v)}" for k, v in was["data"].items())
        action = action.model_copy(update={"configmap": action.configmap.model_copy(
            update={"restart": snap["restart"]})})
    else:
        said = "; ".join(f"{k} {_shown(v)}" for k, v in was.items())
    return action.model_copy(update={"description": f"replaces {said}"})


async def read_deployment(ex, action: Action) -> dict:
    """The workload the action is for, whichever kind it is."""
    kind, name = kinds.split(action.target)
    try:
        return as_dict(await ex._call(getattr(ex._apps, kinds.READ[kind]), name, action.namespace))
    except Exception as exc:
        raise Unsafe(f"cannot read {kinds.noun(action.target)} {action.namespace}/{name}: {error_words(exc)}") from None


# ── access a pod template asks for ───────────────────────────────────────────

def _containers(pod: dict) -> list[dict]:
    return (pod.get("containers") or []) + (pod.get("initContainers") or [])


APPARMOR_NOTE = "container.apparmor.security.beta.kubernetes.io/"


def _groups(template: dict) -> set[int]:
    pod = template.get("spec") or {}
    shared = pod.get("securityContext") or {}
    found = [shared.get("fsGroup"), shared.get("runAsGroup"), *(shared.get("supplementalGroups") or [])]
    found += [(c.get("securityContext") or {}).get("runAsGroup") for c in _containers(pod)]
    return {g for g in found if g is not None}


def grants(template: dict) -> set[str]:
    """What a pod template gives its containers beyond an ordinary pod."""
    pod = template.get("spec") or {}
    out = {name for name in ("hostNetwork", "hostPID", "hostIPC", "shareProcessNamespace") if pod.get(name)}
    out |= {f"host port {p['hostPort']}" for c in _containers(pod) for p in c.get("ports") or [] if p.get("hostPort")}
    out |= {f"host path {(v.get('hostPath') or {}).get('path')}" for v in pod.get("volumes") or [] if v.get("hostPath")}
    for c in _containers(pod):
        sc = c.get("securityContext") or {}
        if sc.get("privileged"):
            out.add(f"privileged container {c.get('name')}")
        out |= {f"capability {cap} for {c.get('name')}" for cap in (sc.get("capabilities") or {}).get("add") or []}
        held = {**(pod.get("securityContext") or {}), **sc}
        if (held.get("seccompProfile") or {}).get("type") == "Unconfined":
            out.add(f"{c.get('name')} runs without a seccomp filter")
        if (held.get("appArmorProfile") or {}).get("type") == "Unconfined":
            out.add(f"{c.get('name')} runs without an AppArmor profile")
        if sc.get("procMount") == "Unmasked":
            out.add(f"{c.get('name')} sees an unmasked /proc")
    notes = (template.get("metadata") or {}).get("annotations") or {}
    out |= {f"{k.removeprefix(APPARMOR_NOTE)} runs without an AppArmor profile" for k, v in notes.items()
            if k.startswith(APPARMOR_NOTE) and v == "unconfined"}
    out |= {f"sysctl {s.get('name')}={s.get('value')}"
            for s in (pod.get("securityContext") or {}).get("sysctls") or []}
    return out


def limits(template: dict) -> set[str]:
    """The restrictions a pod template puts on itself."""
    pod = template.get("spec") or {}
    out = set()
    if pod.get("automountServiceAccountToken") is False:
        out.add("the service account token is not mounted")
    for c in _containers(pod):
        sc = {**(pod.get("securityContext") or {}), **(c.get("securityContext") or {})}
        name = c.get("name")
        if sc.get("runAsUser") not in (None, 0):
            out.add(f"{name} runs as a non-root user")
        if sc.get("runAsNonRoot"):
            out.add(f"{name} must not run as root")
        if sc.get("readOnlyRootFilesystem"):
            out.add(f"{name} has a read-only filesystem")
        if sc.get("allowPrivilegeEscalation") is False:
            out.add(f"{name} may not escalate privileges")
        out |= {f"{name} drops {cap}" for cap in (sc.get("capabilities") or {}).get("drop") or []}
        if (sc.get("seccompProfile") or {}).get("type") not in (None, "Unconfined"):
            out.add(f"{name} has a seccomp profile")
        if (sc.get("appArmorProfile") or {}).get("type") not in (None, "Unconfined"):
            out.add(f"{name} has an AppArmor profile")
        if sc.get("runAsGroup") not in (None, 0):
            out.add(f"{name} runs as a non-root group")
    notes = (template.get("metadata") or {}).get("annotations") or {}
    out |= {f"{k.removeprefix(APPARMOR_NOTE)} has an AppArmor profile" for k, v in notes.items()
            if k.startswith(APPARMOR_NOTE) and v != "unconfined"}
    return out


def more_access(current: dict, other: dict) -> list[str]:
    """What ``other`` may do that ``current`` may not."""
    out = sorted(grants(other) - grants(current))
    out += [f"no longer: {w}" for w in sorted(limits(current) - limits(other))]
    out += [f"group {g}" for g in sorted(_groups(other) - _groups(current))]
    a = (current.get("spec") or {}).get("serviceAccountName") or "default"
    b = (other.get("spec") or {}).get("serviceAccountName") or "default"
    if a != b:
        out.append(f"service account {b} instead of {a}")
    return out


# ── rolling back to an earlier revision ──────────────────────────────────────

async def _revision_pair(ex, action: Action) -> tuple[dict, dict, int, int]:
    """(the workload, what holds the pod template to go back to, current revision, its revision)."""
    dep = await read_deployment(ex, action)
    if kinds.split(action.target)[0] != kinds.DEPLOYMENT:
        try:
            history = kept_revisions(dep, as_dict(await ex._call(
                ex._apps.list_namespaced_controller_revision, action.namespace)).get("items") or [])
        except Exception as exc:
            raise Unsafe(f"cannot read its revision history: {error_words(exc)}") from None
        # going back makes the earlier revision the newest one again, so the highest number is always what is wanted now
        return (dep, *_earlier(action, history, max(history, default=0)))
    if (dep.get("spec") or {}).get("paused"):
        raise Unsafe("the deployment is paused: resume it before rolling it back")
    current = revision_of(dep)
    if not current:
        raise Unsafe("the deployment has no revision number, so there is nothing to go back to")
    try:
        items = as_dict(await ex._call(ex._apps.list_namespaced_replica_set, action.namespace)).get("items") or []
    except Exception as exc:
        raise Unsafe(f"cannot read its revision history: {error_words(exc)}") from None
    return (dep, *_earlier(action, {revision_of(r): r for r in revisions(dep, items)}, current))


def _earlier(action: Action, history: dict[int, dict], current: int) -> tuple[dict, int, int]:
    """(what holds the pod template to go back to, current revision, its revision)."""
    wanted = action.params.get("revision") or max((n for n in history if n < current), default=None)
    if wanted is None or wanted not in history or wanted == current:
        have = ", ".join(str(n) for n in sorted(history) if n != current) or "none"
        raise Unsafe(f"there is no earlier revision {wanted or ''} to go back to (it has: {have})")
    return history[wanted], current, wanted


def _pinned(action: Action, current: int) -> None:
    expected = action.params.get("from_revision")
    if expected and expected != current:
        raise Unsafe(f"the {kinds.noun(action.target)} has been rolled out since this was proposed (it was at revision {expected}, "
                     f"now {current}): look again")


def _checked_templates(dep: dict, rs: dict, wanted: int) -> tuple[dict, dict]:
    template = (dep.get("spec") or {}).get("template") or {}
    target = plain_template((rs.get("spec") or {}).get("template") or {})
    if target == plain_template(template):
        raise Unsafe(f"revision {wanted} has the same pod template as what runs now")
    extra = more_access(template, target)
    if extra:
        raise Unsafe(f"revision {wanted} has more access than what runs now ({'; '.join(extra)}): "
                     "a person rolls that back by hand")
    return copy.deepcopy(template), target


_NAMED = {"containers": "name", "initContainers": "name", "env": "name", "volumes": "name", "volumeMounts": "mountPath",
          "ports": "containerPort"}
_HASHED = re.compile(r"(?i)checksum|hash|sha\d*|digest")


def _leaves(value, path: str, key: str = "", out: dict | None = None) -> dict:
    """path -> value for everything in a pod template, lists of named entries keyed by their names."""
    out = {} if out is None else out
    if isinstance(value, dict) and value:
        for k, v in value.items():
            _leaves(v, f"{path}.{k}" if path else k, k, out)
        return out
    by = _NAMED.get(key)
    if by and isinstance(value, list) and value and all(isinstance(v, dict) and by in v for v in value):
        for v in value:
            _leaves(v, f"{path}[{v[by]}]", "", out)
        return out
    out[path] = value
    return out


def _masked(path: str, value, program: str = ""):
    """``value`` as it may be shown: what looks like a credential in it replaced."""
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return mask_args(value, program=program)
    if isinstance(value, dict):
        return {k: _masked(f"{path}.{k}", v, program) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(path, v, program) for v in value]
    if not isinstance(value, str):
        return value
    env = re.search(r"\.env\[([^\]]+)\]\.value$", path)
    note = path.partition("metadata.annotations.")[2]
    if env or note:
        if note and _HASHED.search(note) and re.fullmatch(r"(sha\d+:)?[0-9a-fA-F]+", value):
            return value
        return mask_value(env.group(1) if env else note, value)
    return mask_text(value, random=False)


def _secrets(value, masked) -> set[str]:
    """The pieces of ``value`` that masking hid."""
    if value == masked:
        return set()
    if isinstance(value, dict):
        return set().union(*(_secrets(v, masked.get(k)) for k, v in value.items()))
    if isinstance(value, list) and isinstance(masked, list) and len(value) == len(masked):
        return set().union(*(_secrets(v, m) for v, m in zip(value, masked)))
    return {str(value)}


def _program(template: dict, path: str) -> str:
    """The program a container's ``args`` are given to: what hides ``-a x`` depends on it."""
    found = re.fullmatch(r"(?:containers|initContainers)\[([^\]]+)\]\.args", path)
    if not found:
        return ""
    pod = template.get("spec") or {}
    return next((str(c["command"][0]) for c in _containers(pod)
                 if c.get("name") == found.group(1) and c.get("command")), "")


def field_changes(current: dict, target: dict) -> list[str]:
    """One line per field a rollback writes. Refused when it would write a credential that nobody could see."""
    def fields(template: dict) -> dict:
        return {**_leaves(template.get("spec") or {}, ""), **_leaves(template.get("metadata") or {}, "metadata")}

    a, b = fields(current), fields(target)
    out = []
    for path in sorted(set(a) | set(b)):
        was, becomes = a.get(path), b.get(path)
        if was == becomes and (path in a) == (path in b):
            continue
        old, new = _masked(path, was, _program(current, path)), _masked(path, becomes, _program(target, path))
        if _secrets(becomes, new) - _secrets(was, old):
            raise Unsafe(f"going back would write {path}, which looks like a credential and can't be shown for "
                         "approval: a person rolls that back by hand")
        out.append(f"{path}: {_shown(old) if path in a else '(not set)'} -> "
                   f"{_shown(new) if path in b else '(removed)'}")
    return out


def rollback_words(current: dict, target: dict) -> str:
    words = template_differences(current, target)
    old = {c.get("name"): c for c in (current.get("spec") or {}).get("containers") or []}
    for c in (target.get("spec") or {}).get("containers") or []:
        for part in ("command", "args"):
            if c.get(part) != (old.get(c.get("name")) or {}).get(part):
                program = str(c["command"][0]) if part == "args" and c.get("command") else ""
                said = " ".join(mask_args(c.get(part) or [], program=program)) or "(none)"
                words.append(f"{c.get('name')} {part} becomes {said}")
    added = referenced({"spec": {"template": target}})[1] - referenced({"spec": {"template": current}})[1]
    words += [f"reads the Secret {name} again" for name in sorted(added)]
    return "\n".join(["; ".join(words), *field_changes(current, target)])


async def prepare_rollback(ex, action: Action) -> Action:
    dep, rs, current, wanted = await _revision_pair(ex, action)
    _pinned(action, current)
    template, target = _checked_templates(dep, rs, wanted)
    return action.model_copy(update={"params": {"revision": wanted, "from_revision": current},
                                     "description": rollback_words(template, target)})


async def snapshot_rollback(ex, action: Action) -> dict:
    if not (action.params.get("revision") and action.params.get("from_revision")):
        raise Unsafe("this rollback is not pinned to a revision, so nobody could have approved it")
    dep, rs, current, wanted = await _revision_pair(ex, action)
    _pinned(action, current)
    template, target = _checked_templates(dep, rs, wanted)
    return {"uid": (dep.get("metadata") or {}).get("uid"), "replicas": (dep.get("spec") or {}).get("replicas"),
            "template": template, "to_template": target, "from_revision": current, "to_revision": wanted}


def template_patch(snap: dict, template: dict) -> list[dict]:
    """A JSON patch that puts ``template`` in place, only on the very same Deployment."""
    return [{"op": "test", "path": "/metadata/uid", "value": snap["uid"]},
            {"op": "replace", "path": "/spec/template", "value": template}]

