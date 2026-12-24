"""A change on a part of a workload's own pods first.

A copy of a StatefulSet has none of its data, a DaemonSet's pods belong to their nodes, and a copy of a queue worker does
real work twice. There the workload itself has to show whether a change helps. So the change goes to a few of its pods and
is held there, a few others are restarted as they are, and the two groups are compared (``causal.judge_pods``). How many
pods there are never changes.

Restarting the others is what makes it a comparison. On real pods of two production clusters, a change that did nothing was
called an improvement in 52% to 78% of tests on memory when the changed pods were compared with pods that had kept running:
a pod that has just started uses less memory, whatever it runs.

How a change is held on a part:

* **StatefulSet**: the ``partition`` of its rolling update. Its last pods get the change, first the highest number, and the
  partition goes down by one only when that pod is up again.
* **DaemonSet**: ``OnDelete`` for as long as the test lasts, and the pods of the chosen nodes are taken away one by one. A pod
  that starts on its own in that time gets the change too, so a DaemonSet is never held longer than the test takes.
* **Deployment**: a rollout without extra pods that may replace one, then one more, and is paused once it has them all.

The test only ever replaces one pod at a time, whichever kind it is: a database of three must not lose its majority over it. The
way back is the owner's own way to replace pods. That may be several at once, so only so few pods get the change that going back
stays within a PodDisruptionBudget, too.

``plan`` and the functions around it only read and decide; ``PartsOnCluster`` is what the executor does with them. While a
part is held, a timer inside the cluster puts everything back at its deadline, whatever becomes of this machine. Whoever
changes the workload in the meantime is never written over, and does not have to wait: their version goes to all pods. What the
test had put there is taken out of it field by field (see ``own_edits``).
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
import re
from dataclasses import asdict, dataclass, field

from . import kinds, undo, volumes
from .kube import FIELD_MANAGER, for_kubectl
from .masking import error_words
from .own_edits import NOTHING, go_is, go_text, named_in, out_ops, stop, taken_out, unless_all_there
from .workload import pods_of, pods_version

logger = logging.getLogger(__name__)

MARK = "sniffdog.io/part"  # on the workload while a part of it is held: whose test that is, for whoever looks at it
MOST = 3  # never more than one pod in so many gets the change first
FEWEST_BESIDE = 2  # one unchanged pod can't show how much pods differ after a restart
HOLD_READY = 86_400  # seconds a changed pod of a Deployment would have to be ready before the next is replaced: it waits
HOLD_DEADLINE = HOLD_READY + 3600  # and so long that wait is no failed rollout
APPLIED = "kubectl.kubernetes.io/last-applied-configuration"  # the file that was applied last, as "kubectl apply" and others keep it
_MARK_PATH, _OWNERS_PATH = f"/metadata/annotations/{MARK.replace('/', '~1')}", "/metadata/managedFields"
CONTROL_PLANE = ("node-role.kubernetes.io/control-plane", "node-role.kubernetes.io/master")
ALIKE = ("node.kubernetes.io/instance-type", "kubernetes.io/arch", "topology.kubernetes.io/zone")  # what makes a kind of node
SCALES = {kinds.DEPLOYMENT: "Deployment", kinds.STATEFULSET: "StatefulSet", kinds.DAEMONSET: "DaemonSet"}


def mark_text(whose: str, size: int, of: int, until: float) -> str:
    """What stands on a workload while a part of it is held: whose test that is, and when it is over for certain."""
    at = _dt.datetime.fromtimestamp(until, _dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    return f"{whose}: Sniffdog tests a change on {size} of its {of} pods, until {at} UTC at the latest"


def read_mark(text: str) -> tuple[str, float]:
    """(whose test it is, when that is over for certain; 0 where the mark doesn't say)."""
    until = re.search(r"until (\d{4}-\d\d-\d\d \d\d:\d\d) UTC", text)
    return text.partition(":")[0].strip(), _dt.datetime.strptime(until[1], "%Y-%m-%d %H:%M").replace(
        tzinfo=_dt.timezone.utc).timestamp() if until else 0.0


class NoPart(Exception):
    """This workload can't be changed on a part first; it can still be changed as a whole and checked before and after."""


class WontStick(Exception):
    """A change made here would be undone by something else, or stand in its way: nothing is changed at all."""


class Elsewhere(Exception):
    """The cluster that is connected now is not the one the test ran on: a workload of the same name there is another one."""


@dataclass
class Plan:
    """Which pods get the change first, and which are restarted as they are."""

    of: int  # pods it runs
    size: int  # so many get the change first
    beside: int  # so many others are restarted as they are
    changed: list[str] = field(default_factory=list)  # pods of a StatefulSet, nodes of a DaemonSet, [] of a Deployment
    unchanged: list[str] = field(default_factory=list)
    stays: bool = True  # whether a part that helped can wait there to be shipped

    def to_dict(self) -> dict:
        return asdict(self)


# ── what stands in the way ───────────────────────────────────────────────────

def owned(obj: dict, namespace: str, target: str) -> None:
    """Refuse what an operator manages: it would put its own version back."""
    if boss := kinds.owner(obj):
        raise WontStick(f"{kinds.where(namespace, target)} belongs to {boss.get('kind')} {namespace}/{boss.get('name')}, which would "
                        f"put its own version back: make the change in that {boss.get('kind')}")


def unsettled(kind: str, obj: dict) -> None:
    """Refuse a workload whose pods don't follow its template by themselves right now."""
    spec = obj.get("spec") or {}
    if kinds.replaced_by_hand(obj):
        raise WontStick("its pods are only replaced when somebody deletes them (updateStrategy OnDelete), so a change here would "
                        "reach none of them: change it and delete its pods by hand, or set RollingUpdate")
    if kinds.partition(obj):
        raise WontStick(f"a staged rollout holds back its first {kinds.partition(obj)} pods (partition): finish that first")
    if spec.get("paused"):
        raise WontStick("its rollout is paused, so a change would reach none of its pods: resume it first")
    if mark := ((obj.get("metadata") or {}).get("annotations") or {}).get(MARK):  # one that is over is taken off before this
        raise WontStick(f"another test still holds a change on some of its pods ({mark}): ship that one or put it back first")


def _scaled_by(kind: str, name: str, autoscalers: list[dict]) -> list[dict]:
    return [a for a in autoscalers if (a.get("spec") or {}).get("scaleTargetRef", {}).get("kind") == SCALES[kind]
            and (a.get("spec") or {}).get("scaleTargetRef", {}).get("name") == name]


def _may_scale(kind: str, name: str, autoscalers: list[dict]) -> str:
    """The name of an autoscaler that may change how many pods this workload runs, or ""."""
    for a in _scaled_by(kind, name, autoscalers):
        spec = a.get("spec") or {}
        if (spec.get("minReplicas") or 1) != spec.get("maxReplicas"):
            return (a.get("metadata") or {}).get("name") or "of it"
    return ""


def number_is_not_ours(autoscaler: dict, where: str, wanted: int | None) -> str:
    """Why a number of pods set by hand would not last on an autoscaled workload, and the change that does."""
    meta, spec = autoscaler.get("metadata") or {}, autoscaler.get("spec") or {}
    name, low, high = meta.get("name"), spec.get("minReplicas") or 1, spec.get("maxReplicas") or 0
    said = f"the autoscaler {name} sets how many pods {where} runs (now {low} to {high}) and would write over any other number"
    if boss := next((o for o in meta.get("ownerReferences") or [] if o.get("kind") == "ScaledObject"), None):
        return f"{said}. It is made by KEDA's ScaledObject {boss.get('name')}: change the minReplicaCount there"
    if wanted is None or wanted < low:
        return f"{said}. Change its minReplicas or maxReplicas instead"
    both = {"minReplicas": wanted, **({"maxReplicas": wanted} if wanted > high else {})}
    patch = json.dumps({"spec": both}, separators=(",", ":"))
    return (f"{said}. For at least {wanted} pods change its {' and '.join(both)} instead: kubectl -n {meta.get('namespace')} patch hpa {name} "
            f"-p '{patch}'")


def autoscaled(kind: str, name: str, autoscalers: list[dict] | None) -> None:
    """A StatefulSet's part is counted from its end: pods an autoscaler adds there would get the change too."""
    if kind == kinds.STATEFULSET and (called := _may_scale(kind, name, autoscalers or [])):
        raise WontStick(f"the autoscaler {called} may change how many pods it runs while the test holds the change on some of "
                        "them: set its minReplicas and maxReplicas to the same number for the test")


def fixed_size(kind: str, name: str, autoscalers: list[dict] | None) -> bool:
    """Whether nothing scales it, as far as can be read. A hold ends with the next change to the workload, and an autoscaler
    would soon make one."""
    return autoscalers is not None and not _may_scale(kind, name, autoscalers)


def _covers(budget: dict, labels: dict) -> bool:
    selector = (budget.get("spec") or {}).get("selector")
    if selector is None:
        return False  # one without a selector covers no pod, and one with an empty selector every pod

    def fits(e: dict) -> bool:
        has, among = e.get("key") in labels, labels.get(e.get("key")) in (e.get("values") or [])
        return {"In": among, "NotIn": not among, "Exists": has, "DoesNotExist": not has}.get(e.get("operator"), True)

    return all(labels.get(k) == v for k, v in (selector.get("matchLabels") or {}).items()) and all(
        map(fits, selector.get("matchExpressions") or []))


def away_at_once(kind: str, obj: dict, size: int, of: int) -> int:
    """How many of ``size`` changed pods may be away at once when they go back. A Deployment replaces them all together, the other
    kinds as many as their owner lets them, which is one where nothing is said. (On the way there it is one at a time.)"""
    if kind == kinds.DEPLOYMENT:
        return size
    most = (((obj.get("spec") or {}).get("updateStrategy") or {}).get("rollingUpdate") or {}).get("maxUnavailable") or 1
    if isinstance(most, str) and most.endswith("%"):
        most = -(-of * int(most[:-1]) // 100)
    return min(size, max(int(most), 1))


def budgeted(kind: str, obj: dict, budgets: list[dict], size: int, of: int) -> tuple[int, str]:
    """Somebody said how many of these pods may be missing. When that is none right now, none is taken away. Else how many pods may
    get the change, at most ``size``, so that no more are missing when they go back: no rollout asks a budget. And its name."""
    labels = (((obj.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    mine = [b for b in budgets if _covers(b, labels)]
    if len(mine) > 1:
        raise WontStick(f"more than one PodDisruptionBudget covers its pods ({', '.join(sorted(map(_name, mine)))}), and Kubernetes "
                        "lets none of them go then: a pod that takes a change is away for a moment")
    allowed = (mine[0].get("status") or {}).get("disruptionsAllowed") if mine else None
    if allowed == 0:
        raise WontStick(f"its PodDisruptionBudget {_name(mine[0])} allows no pod to be missing right now, and a pod that takes a change "
                        "is away for a moment")
    if allowed is None or away_at_once(kind, obj, size, of) <= allowed:
        return size, ""
    return int(allowed), _name(mine[0])


# ── which pods ───────────────────────────────────────────────────────────────

def alive(pods: list[dict]) -> list[dict]:
    return [p for p in pods if not (p.get("metadata") or {}).get("deletionTimestamp")]


def _name(obj: dict) -> str:
    return (obj.get("metadata") or {}).get("name") or ""


def revision_of(kind: str, pod: dict) -> str:
    return ((pod.get("metadata") or {}).get("labels") or {}).get(kinds.REVISION_LABEL[kind]) or ""


def plan(kind: str, obj: dict, pods: list[dict], nodes: list[dict] | None, wanted: int) -> Plan:
    """Which pods get the change first: ``wanted`` of them where there are enough, never more than one in ``MOST``, and at
    least one. Raises ``NoPart`` where one group can't be compared with another."""
    pods, seen = alive(pods), kinds.like_deployment(kind, obj)
    n = (seen.get("spec") or {}).get("replicas")
    n = 1 if n is None else int(n)
    if n < 2:
        raise NoPart("it runs a single pod, so there is no unchanged one to compare it with" if n else "it runs no pods")
    status = seen.get("status") or {}
    if kinds.all_at_once(obj):
        raise NoPart("its strategy is Recreate: two versions of it must not run side by side")
    if (status.get("updatedReplicas") or 0) < n or len({revision_of(kind, p) for p in pods}) > 1:
        raise NoPart("another rollout of it is not finished")
    if len(pods) != n or not all(map(kinds.is_ready, pods)):
        raise NoPart(f"only {sum(map(kinds.is_ready, pods))} of its {n} pods are ready")
    size = max(1, min(wanted, n // MOST))
    beside = min(max(size, FEWEST_BESIDE), n - size)
    if kind == kinds.STATEFULSET:
        numbers = sorted((kinds.ordinal(_name(p)) for p in pods), reverse=True)
        name = _name(obj)
        return Plan(n, size, beside, [f"{name}-{i}" for i in numbers[:size]], [f"{name}-{i}" for i in numbers[size:size + beside]])
    if kind == kinds.DAEMONSET:
        return Plan(n, size, beside, *_choose_nodes(pods, nodes, size, beside))
    return Plan(n, size, beside)


def _choose_nodes(pods: list[dict], nodes: list[dict] | None, size: int, beside: int) -> tuple[list[str], list[str]]:
    """The nodes whose pods get the change, one of each kind of node before a second of any, and next to each of them one
    of its own kind that does not. The control plane's nodes are only taken when there are no others."""
    labels = {_name(n): (n.get("metadata") or {}).get("labels") or {} for n in nodes or []}
    here = sorted({(p.get("spec") or {}).get("nodeName") or "" for p in pods} - {""})
    ordinary = [n for n in here if not any(k in labels.get(n, {}) for k in CONTROL_PLANE)]
    if len(ordinary) >= size + min(beside, 1):
        here = ordinary
    groups: dict[tuple, list[str]] = {}
    for n in here:
        groups.setdefault(tuple(labels.get(n, {}).get(k) for k in ALIKE), []).append(n)
    order = sorted(groups.values(), key=lambda g: (-len(g), g))
    changed, unchanged = [], []
    while len(changed) < size and any(order):
        for g in order:
            if g and len(changed) < size:
                changed.append(g.pop(0))
                if g and len(unchanged) < beside:
                    unchanged.append(g.pop(0))
    rest = [n for g in order for n in g]
    return changed, unchanged + rest[:beside - len(unchanged)]


# ── how a part is held, let go and put back ──────────────────────────────────

def _strategy_path(kind: str) -> str:
    return "strategy" if kind == kinds.DEPLOYMENT else "updateStrategy"


def held_fields(kind: str, obj: dict) -> dict:
    """What holds the change on the first pod, as fields of the workload's spec. It gets the next one only when that is up
    (``widen_patch``): a Deployment would replace all of a part at once, and no controller asks a PodDisruptionBudget."""
    if kind == kinds.STATEFULSET:
        n = (obj.get("spec") or {}).get("replicas")
        return {"updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"partition": (1 if n is None else n) - 1}}}
    if kind == kinds.DAEMONSET:
        return {"updateStrategy": {"type": "OnDelete"}}
    return {"strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}},
            "minReadySeconds": HOLD_READY, "progressDeadlineSeconds": HOLD_DEADLINE}


def _hold(record: dict) -> tuple[tuple[str, ...], dict[str, list]]:
    """Where in the spec a hold shows, and what stands there while it is on. The jobs in the cluster and this program go by the
    same, so they never disagree about whose it is."""
    size, of = record["plan"]["size"], record["plan"]["of"]
    if record["kind"] == kinds.STATEFULSET:
        return ("updateStrategy", "rollingUpdate"), {"partition": list(range(of - size, of))}
    if record["kind"] == kinds.DAEMONSET:
        return ("updateStrategy",), {"type": ["OnDelete"]}
    return ("strategy", "rollingUpdate"), {"maxSurge": [0], "maxUnavailable": list(range(1, size + 1))}


def _held_there(record: dict, spec: dict) -> bool:
    """Whether the workload replaces its pods the way this test told it to (which may be how its owner has it, too)."""
    way, values = _hold(record)
    for step in way:
        spec = spec.get(step) or {}
    return all(spec.get(name) in among for name, among in values.items())


def holding(kind: str) -> list[str]:
    """The fields of its spec, beside the pod template, that keep a change on some of its pods."""
    return [_strategy_path(kind), *(["minReadySeconds", "progressDeadlineSeconds", "paused"] if kind == kinds.DEPLOYMENT else [])]


def fields_before(kind: str, obj: dict) -> dict:
    """The same fields as the workload's owner has them; None where there are none."""
    spec = obj.get("spec") or {}
    return {name: copy.deepcopy(spec.get(name)) for name in holding(kind)}


def _write(fields: dict) -> list[dict]:
    return [{"op": "add", "path": f"/spec/{name}", "value": value} for name, value in fields.items()]  # null removes it


def _is(uid: str) -> dict:
    return {"op": "test", "path": "/metadata/uid", "value": uid}


def _marked(record: dict, obj: dict) -> bool:
    """Whether the mark of this very test is on it."""
    return ((obj.get("metadata") or {}).get("annotations") or {}).get(MARK) == record["mark"]


def _as_seen(obj: dict, ops: list[dict]) -> list[dict]:
    """These writes, only where everything they replace in the spec is still as it was read. (Not the whole object: its status
    changes all the time.)"""
    fields = dict.fromkeys(op["path"].split("/")[2] for op in ops if op["path"].startswith("/spec/"))
    return [_is(obj["metadata"]["uid"]), *({"op": "test", "path": f"/spec/{f}", "value": obj["spec"].get(f)} for f in fields), *ops]


def begin_patch(kind: str, obj: dict, template: dict, mark: str) -> list[dict]:
    """The one write that brings the change to the first pod and holds it there: never first the change and then the hold."""
    notes = [] if (obj["metadata"].get("annotations")) else [{"op": "add", "path": "/metadata/annotations", "value": {}}]
    return _as_seen(obj, [{"op": "replace", "path": "/spec/template", "value": template}, *_write(held_fields(kind, obj)), *notes,
                          {"op": "add", "path": _MARK_PATH, "value": mark}])


def _ours(record: dict) -> list[dict]:
    """Only onto the workload that has this test's mark on it."""
    return [_is(record["uid"]), {"op": "test", "path": _MARK_PATH, "value": record["mark"]}]


def _with_change(record: dict) -> list[dict]:
    return [*_ours(record), {"op": "test", "path": "/spec/template", "value": record["now"]["template"]}]


def widen_patch(record: dict, size: int) -> list[dict]:
    """One more pod may take the change: ``size`` of them from now on."""
    if record["kind"] == kinds.STATEFULSET:
        way, before, now = "updateStrategy/rollingUpdate/partition", *(record["plan"]["of"] - n for n in (size - 1, size))
    else:
        way, before, now = "strategy/rollingUpdate/maxUnavailable", size - 1, size
    return [*_with_change(record), {"op": "test", "path": f"/spec/{way}", "value": before},
            {"op": "replace", "path": f"/spec/{way}", "value": now}]


def _loose(record: dict) -> dict:
    """What holds a Deployment beside its strategy, as its owner had it. The other kinds have nothing of the sort."""
    return {k: v for k, v in record["was"]["fields"].items() if k != _strategy_path(record["kind"])}


def pause_patch(record: dict) -> list[dict]:
    """A Deployment's part is up: hold it by a pause from now on, which counts its new pods as available again. Its
    strategy stays: a paused Deployment that may surge adds pods."""
    return [*_with_change(record), *_write({**_loose(record), "paused": True})]


def back_patch(record: dict) -> list[dict]:
    """The tested change out of the template, and nothing else: also when somebody has restarted it since, or set another image."""
    return [*_ours(record), *out_ops(record["was"]["template"], record["now"]["template"], "/spec/template"), *_write(_loose(record))]


def lift_patch(record: dict) -> list[dict]:
    """The hold and the mark: the version stays, whoever's it is by now, and its pods follow it as their owner meant them to."""
    return [*_ours(record), *_write(record["was"]["fields"]), {"op": "remove", "path": _MARK_PATH}]


def rest_patch(record: dict) -> list[dict]:
    """What is still ours where somebody has put their own strategy back: the mark, and a Deployment may be paused."""
    return [*_ours(record), *_write(_loose(record)), {"op": "remove", "path": _MARK_PATH}]


def owners_patch(record: dict) -> list[dict]:
    """Who has set which field, as it was written down before the test. Else every field the test has touched would be ours from now
    on, and the next ``kubectl apply --server-side`` or Helm upgrade would stop there with a conflict. It has to be a write of its
    own: one that changes anything else makes us the owner again. It only works where the workload is exactly what it was: what
    somebody has set since is theirs, and their list the newer one. Empty where the cluster keeps no such list."""
    if not record.get("owners"):
        return []
    was = {"template": record["was"]["template"], **record["was"]["fields"]}
    return [_is(record["uid"]), *({"op": "test", "path": f"/spec/{name}", "value": value} for name, value in was.items()),
            {"op": "replace", "path": _OWNERS_PATH, "value": record["owners"]}]


def _without_us(record: dict, now: list[dict]) -> list[dict]:
    """The list as it is by now, without what this test has set: nobody has to fight for that. What we had set before stays ours."""
    def ours(entry: dict) -> bool:
        return entry.get("manager") == FIELD_MANAGER and not entry.get("subresource")

    return [*(m for m in now if not ours(m)), *(m for m in record["owners"] if ours(m))]


def _file(text: str | None):
    """The pod template in the file that somebody has applied, as ``kubectl apply`` keeps it with the workload."""
    try:
        return json.loads(text or "")["spec"]["template"]
    except (ValueError, KeyError, TypeError):
        return NOTHING


def _applied_since(record: dict, obj: dict):
    """The one that was applied since the test began; ``NOTHING`` when nobody has."""
    text = ((obj.get("metadata") or {}).get("annotations") or {}).get(APPLIED)
    return NOTHING if text == record.get("applied") else _file(text)


def clear_whose(obj: dict, template: dict) -> bool:
    """Whether it can still be told after an hour whose setting is whose, when the change stays that long on some pods. It helped,
    so the next deploy may well have it in it, and must not lose it again. Or it knows nothing of it, and must not carry it to all
    pods. Whoever uses kubectl by hand touches the one field they mean. A file that is applied has to name every setting that
    changes: then what stands there afterwards is what the file says. No other tool leaves a trace of what its files say."""
    meta = obj["metadata"]
    notes = meta.get("annotations") or {}
    if (meta.get("labels") or {}).get("app.kubernetes.io/managed-by") == "Helm" or "meta.helm.sh/release-name" in notes:
        return False
    for entry in meta.get("managedFields") or []:
        who = str(entry.get("manager") or "")
        by_hand = who == FIELD_MANAGER or who.startswith("kubectl") and who != "kubectl-replace"
        if not entry.get("subresource") and who != "kube-controller-manager" and (entry.get("operation") == "Apply" or not by_hand):
            return False
    return APPLIED not in notes or named_in(_file(notes[APPLIED]), obj["spec"]["template"], template)


def taken_off(record: dict, obj: dict) -> tuple[list[dict], str]:
    """(what to write so that nothing of this test is left on the workload, whose version it runs then). Field by field: what
    somebody else has set since stays. Whose: "ours" went back to what it was before, "before" somebody else had put back,
    "theirs" is another one, and "kept" is another one that has the tested change of its own accord. No writes when nothing of ours
    is on it."""
    spec, was, now, kind = obj["spec"], record["was"], record["now"], record["kind"]
    path, held = _strategy_path(kind), _held_there(record, spec)
    there = spec.get("template")
    in_it = taken_out(there, was["template"], now["template"]) != there
    left = taken_out(there, was["template"], now["template"], _applied_since(record, obj)) if in_it else there
    whose = "before" if there == was["template"] else "ours" if left == was["template"] else "kept" if in_it and left == there else "theirs"
    if not _marked(record, obj) and not (held and spec.get(path) != was["fields"][path]):  # nothing waits here for its time any more
        return [], "kept" if in_it else whose
    fields = {path: was["fields"][path]} if held else {}
    if kind == kinds.DEPLOYMENT:
        ours = {"paused": True, "minReadySeconds": HOLD_READY, "progressDeadlineSeconds": HOLD_DEADLINE}
        fields |= {name: was["fields"][name] for name, value in ours.items() if spec.get(name) == value}
    fields = {name: value for name, value in fields.items() if spec.get(name) != value}
    back = [{"op": "replace", "path": "/spec/template", "value": left}] if left != there else []
    return [*back, *_write(fields), *([{"op": "remove", "path": _MARK_PATH}] if _marked(record, obj) else [])], whose


# ── the timer in the cluster ─────────────────────────────────────────────────

LIFT_AFTER = 180.0  # seconds after "back" has had its turn
FREE_AFTER = 300.0
REST_AFTER = 360.0
END_AFTER = 2700.0


def _filed(record: dict, then: str) -> str:
    """``then``, where somebody has applied another file since the test began, and the tested change is still there because the file
    has it. A job in the cluster can't read the file. But one that has named the setting before decides about it, see
    ``clear_whose``. Of any other it is only certain when it has changed nothing else: had it brought anything new, such as the next
    image, it might as well know nothing of the tested change."""
    same_file = go_is(f"(index .metadata.annotations {go_text(APPLIED)})", record.get("applied"))
    out = f"{{{{if {same_file}}}}}{{{{else}}}}{then}{{{{end}}}}"
    return out if record.get("named") else f"{{{{if {go_is('.spec.template', record['now']['template'])}}}}}{out}{{{{end}}}}"


def unless_filed(record: dict) -> str:
    """A template that kubectl fails on once somebody has applied a file with the very change in it: then it is theirs."""
    return _filed(record, stop("somebody has applied a file with this change"))


def unless_ours(record: dict) -> str:
    """A template that kubectl fails on for as long as the tested change is in the workload's template (where ``back_patch`` works)."""
    return unless_all_there(record["was"]["template"], record["now"]["template"], "it still has the change",
                            first="{{$e := true}}" + _filed(record, "{{$e = false}}"))


def if_held(record: dict, held: bool) -> str:
    """A template that kubectl only gets through while the workload is held by this test, or only when it is not."""
    way, values = _hold(record)
    all_of = " ".join("(or " + " ".join(f"({go_is(f'.{name}', v)})" for v in among) + ")" for name, among in values.items())
    yes, no = ("", stop("the test does not hold it any more")) if held else (stop("the test still holds it"), "")
    out = f"{{{{if and {all_of}}}}}{yes}{{{{else}}}}{no}{{{{end}}}}"
    for step in reversed(("spec", *way)):
        out = f"{{{{with .{step}}}}}{out}{{{{else}}}}{no}{{{{end}}}}"
    return out


def _plural(kind: str) -> str:
    return "deployments" if kind == kinds.DEPLOYMENT else undo.OTHER_KINDS[kind][2]


def timer_base(timer: str) -> str:
    return f"sniffdog-undo-{timer.removeprefix('ch_')}"


def timer_jobs(record: dict) -> dict[str, float]:
    """The timer's jobs and how long after its deadline each has its turn. The next three go by what they find on the workload, and
    where it is not theirs to do they do nothing, however late or often they run:

    ``back``  the tested change is in it: it is taken out; and then the hold, unless somebody has taken that off already.
    ``lift``  the change is not in it, and our hold is on: their version stays as it is, and the hold goes.
    ``rest``  neither the change nor the hold: only the mark goes, and a Deployment's pause.

    ``free`` is for a StatefulSet, which waits for a broken pod before it replaces it: what still runs the change is deleted
    then, one at a time. It is only let loose by one of the others that worked.

    ``end`` comes long after all of them, and first here: everything else belongs to it. Whatever has become of the workload,
    and of the others, it takes all of the timer away."""
    base = timer_base(record["timer"])
    return {f"{base}-end": END_AFTER, f"{base}-back": 0.0, f"{base}-lift": LIFT_AFTER, f"{base}-rest": REST_AFTER,
            **({f"{base}-free": FREE_AFTER} if record["kind"] == kinds.STATEFULSET else {})}


def guard_name(record: dict) -> str:
    return f"{timer_base(record['timer'])}-guard"


def timer_steps(record: dict, namespace: str, generation: int = 0, lasts: float = 0.0) -> dict[str, list[list[str]]]:
    """What each job runs, as kubectl's arguments, in order and none after one that failed.

    ``guard`` is there while a part only waits to be shipped (then ``generation`` is the workload's, and ``lasts`` how many
    seconds that may take). It waits for the next change to the workload, whoever makes it, and ends the hold: everything
    goes back, or if that is not possible because there is a new version, ``lift`` has its turn within a minute."""
    plural, name = _plural(record["kind"]), record["name"]
    end, back, lift, rest, *free = timer_jobs(record)
    guard = guard_name(record)
    on = [plural, name, "-n", namespace]

    def gone(me: str) -> list[str]:
        """This one has put things right, so the others go. The last of all takes ``end`` with it, and that everything else.
        The job itself comes last: when it is deleted, the pod that does all this goes too."""
        others = [n for n in (back, lift, rest, guard) if n != me] if me not in free else []
        last = [] if free and me not in free else [end]
        return ["delete", "cronjobs", *others, *last, me, "-n", namespace, "--ignore-not-found", "--wait=false"]

    def patch(file: str, *more: str) -> list[str]:
        return ["patch", *on, "--type=json", "--patch-file", f"{undo.SNAP_MOUNT}/{file}.json", *more]

    def only(file: str) -> list[str]:
        return ["get", *on, "-o", f"go-template-file={undo.SNAP_MOUNT}/{file}.tpl"]

    def set_(job: str, spec: dict) -> list[str]:
        return ["patch", "cronjobs", job, "-n", namespace, "--type=merge", "-p", json.dumps({"spec": spec}, separators=(",", ":"))]

    # "owners" fails where somebody has changed something beside the test. Then the last job cleans up, within minutes
    owners = [*([] if free else [set_(end, {"schedule": "*/5 * * * *"})]), patch("owners")] if record.get("owners") else []

    def all_back(me: str, **let) -> list[list[str]]:
        return [only("filed"), patch("back"), *[set_(f, {"suspend": False, **let}) for f in free], only("held"), patch("lift"), *owners,
                gone(me)]

    # tried without a write first: that fails without a word where the test's mark is gone, and what a template fails on is printed
    tried = "--dry-run=server"
    let = [set_(f, {"suspend": False}) for f in free]
    out = {end: [["delete", "cronjobs", back, lift, rest, guard, *free, end, "-n", namespace, "--ignore-not-found", "--wait=false"]],
           back: all_back(back),
           lift: [patch("lift", tried), only("changed"), only("held"), patch("lift"), *let, gone(lift)],
           rest: [patch("rest", tried), only("changed"), only("loose"), patch("rest"), *let, gone(rest)]}
    for f in free:
        # until the first changed pod has been seen, its version is only known as "not the one from before"
        version = f"={record['became']}" if record.get("became") else f"!={record['revision']}"
        out[f] = [*undo.free_steps(namespace, f"{record['selector']},{kinds.REVISION_LABEL[record['kind']]}{version}",
                                   record["plan"]["changed"], record["born"]), gone(f)]
    if generation:
        out[guard] = [["wait", *on, f"--for=jsonpath={{.metadata.generation}}={generation + 1}", f"--timeout={int(lasts)}s"],
                      set_(lift, {"schedule": "* * * * *"}), set_(rest, {"schedule": "*/3 * * * *"}),
                      *all_back(guard, schedule="*/5 * * * *")]
    return out


def trial_steps(record: dict, namespace: str) -> list[list[str]]:
    """What the timer has to be able to do here, tried before anything is changed and without changing anything: read the workload and
    its own files, write to the workload, take a stuck pod away, and clear itself away."""
    on, tried = [_plural(record["kind"]), record["name"], "-n", namespace], "--dry-run=server"
    stuck = [["delete", "pods", *record["plan"]["changed"], "-n", namespace, "--ignore-not-found", "--wait=false", tried]]
    return [["get", *on, "-o", f"go-template-file={undo.SNAP_MOUNT}/changed.tpl"],
            ["patch", *on, "--type=json", "--patch-file", f"{undo.SNAP_MOUNT}/try.json", tried],
            *(stuck if record["kind"] == kinds.STATEFULSET else []),
            ["delete", "cronjobs", next(iter(timer_jobs(record))), "-n", namespace, tried]]


def timer_bodies(record: dict, namespace: str, deadline: float, image: str) -> list[tuple[str, dict]]:
    """(kind, body) of everything the timer needs, in the order it is made: first the job that all the others belong to. It may
    touch this one workload, its own jobs and, for a StatefulSet, the pods that got the change. ``record["place"]``: what lets its
    pods in and onto a node here (``undo.where_it_runs``)."""
    base, jobs, place = timer_base(record["timer"]), timer_jobs(record), record.get("place") or {}
    labels = {undo.UNDO_LABEL: record["timer"], **undo.MANAGED}
    note = {"sniffdog.io/purpose": "puts a change that is tested on a part of the pods back when its time is up; safe to delete",
            "sniffdog.io/target": kinds.where(namespace, kinds.target(record["kind"], record["name"]))}

    def meta(name: str) -> dict:
        return {"name": name, "namespace": namespace, "labels": dict(labels), "annotations": dict(note)}

    rules = [{"apiGroups": ["apps"], "resources": [_plural(record["kind"])], "resourceNames": [record["name"]],
              "verbs": ["get", "list", "watch", "patch"]},
             {"apiGroups": ["batch"], "resources": ["cronjobs"], "resourceNames": [*jobs, guard_name(record)],
              "verbs": ["get", "patch", "delete"]}]
    if record["kind"] == kinds.STATEFULSET:  # to list and to watch can't be limited by name in Kubernetes
        rules += [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]},
                  {"apiGroups": [""], "resources": ["pods"], "resourceNames": sorted(record["plan"]["changed"]),
                   "verbs": ["delete"]}]
    group, steps = "rbac.authorization.k8s.io", timer_steps(record, namespace)
    clocks = [("CronJob", undo.timer_job(job, namespace, deadline + after, image, base, labels, note, steps[job],
                                         snapshot="" if job.endswith("-end") else f"{base}-snapshot", suspended=job.endswith("-free"),
                                         place=place))
              for job, after in jobs.items()]
    files = {"back.json": for_kubectl(back_patch(record)), "lift.json": for_kubectl(lift_patch(record)),
             "rest.json": for_kubectl(rest_patch(record)), "owners.json": for_kubectl(owners_patch(record)),
             "try.json": for_kubectl([_is(record["uid"])]), "filed.tpl": unless_filed(record), "changed.tpl": unless_ours(record),
             "held.tpl": if_held(record, True), "loose.tpl": if_held(record, False)}
    # a pod template may hold a password: a Secret, where this account may make one. And nobody rewrites what goes back
    kept = {"apiVersion": "v1", "metadata": meta(f"{base}-snapshot"), "immutable": True}
    out = [clocks[0],
           ("ServiceAccount", {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": meta(base)}),
           ("Role", {"apiVersion": f"{group}/v1", "kind": "Role", "metadata": meta(base), "rules": rules}),
           ("RoleBinding", {"apiVersion": f"{group}/v1", "kind": "RoleBinding", "metadata": meta(base),
                            "roleRef": {"apiGroup": group, "kind": "Role", "name": base},
                            "subjects": [{"kind": "ServiceAccount", "name": base, "namespace": namespace}]}),
           ("Secret", {**kept, "kind": "Secret", "type": "Opaque", "stringData": files}) if place.get("sealed") else
           ("ConfigMap", {**kept, "kind": "ConfigMap", "data": files})]
    return [*out, *clocks[1:]]


def guard_body(record: dict, namespace: str, generation: int, lasts: float, now: float, image: str) -> dict:
    """The job that ends a hold as soon as somebody else changes the workload (see ``timer_steps``). It starts within a
    minute, and waits."""
    like = timer_bodies(record, namespace, now, image)[-1][1]["metadata"]
    base, name = timer_base(record["timer"]), guard_name(record)
    out = undo.timer_job(name, namespace, now, image, base, like["labels"], like["annotations"],
                         timer_steps(record, namespace, generation, lasts)[name], snapshot=f"{base}-snapshot",
                         place=record.get("place"))
    if owner := record.get("owner"):
        out["metadata"]["ownerReferences"] = [owner]
    return out


# ── what the executor does with it ───────────────────────────────────────────

CHANGED, BESIDE, UP = "changed", "beside", "up"  # what a part is waiting for on its way up


def _number_wanted(action, obj: dict) -> int:
    """How many pods this action would have the workload run."""
    n, now = action.params.get("replicas"), (obj.get("spec") or {}).get("replicas")
    return int(n) if n is not None else max(0, (1 if now is None else int(now)) + int(action.params["delta"]))


class PartsOnCluster:
    """The part of ``K8sDeploymentExecutor`` that changes some pods first. Everything a step needs to know is read from the
    cluster and from the record of the test, so a step can be repeated, and another process can put a part back."""

    # ── reading ──────────────────────────────────────────────────────────

    async def _raw(self, namespace: str, target: str, ops: list[dict] | None = None, *, dry_run: bool = False) -> dict:
        """The workload exactly as the server writes it, after a JSON patch when one is given. The client's own models drop
        empty fields, and a test that compares a whole template (as the timer's do) would then never match."""
        kind, name = kinds.split(target)
        if self._api is None:  # a test's cluster answers in the server's own words
            if ops is None:
                return await self._workload(namespace, target)
            return dict(await self._patch("deployment", target, namespace, ops, **({"dry_run": "All"} if dry_run else {})))
        from . import kube

        path = f"/apis/apps/v1/namespaces/{namespace}/{_plural(kind)}/{name}"
        if ops is None:
            return await self._call(kube.get_json, self._api, path)
        status, data = await self._call(kube.request, self._api, "PATCH", path, body=kube.as_go_writes(ops),
                                        params=[("dryRun", "All")] if dry_run else None,
                                        content_type="application/json-patch+json")
        if not 200 <= status <= 299:
            raise kube.api_error(status, kube._reason(data))
        return json.loads(data)

    async def _cluster(self) -> str:
        """Which cluster this is; "" when that can't be told."""
        from . import kube

        return await self._call(kube.cluster_id) if self._api is not None else ""

    async def _same_cluster(self, record: dict) -> None:
        if (then := record.get("cluster")) and (now := await self._cluster()) and now != then:
            raise Elsewhere("the test ran on another cluster than the one that is connected now")

    async def _survey(self, namespace: str, target: str) -> dict:
        """Everything that decides whether and how a part can be changed. What can't be read is no reason to go on."""
        kind = kinds.split(target)[0]
        try:
            obj = await self._raw(namespace, target)
            owned(obj, namespace, target)
            unsettled(kind, obj)
            pods = await self._pods(namespace, obj)
        except (NoPart, WontStick):
            raise
        except Exception as exc:
            raise WontStick(f"{kinds.where(namespace, target)} can't be read: {error_words(exc)}") from None
        budgets = await self._list("a PodDisruptionBudget", self._policy, "list_namespaced_pod_disruption_budget", namespace)
        scalers = None
        try:
            scalers = await self._list("an autoscaler", self._autoscaling, "list_namespaced_horizontal_pod_autoscaler", namespace)
        except WontStick:
            if kind == kinds.STATEFULSET:
                raise
        nodes = None
        if kind == kinds.DAEMONSET:
            try:
                nodes = (await self._listed(self._core.list_node))
            except Exception as exc:  # noqa: BLE001 - their kinds only make a better choice
                logger.info("cannot read the nodes: %s", error_words(exc))
        return {"obj": obj, "pods": pods, "budgets": budgets, "autoscalers": scalers, "nodes": nodes}

    async def _listed(self, method, *args) -> list[dict]:
        from .executors import _api_dict

        return _api_dict(await self._call(method, *args)).get("items") or []

    async def _list(self, what: str, client, method: str, namespace: str) -> list[dict]:
        if client is None:
            raise WontStick(f"whether {what} covers it can't be read here")
        try:
            return await self._listed(getattr(client, method), namespace)
        except Exception as exc:  # noqa: BLE001
            raise WontStick(f"whether {what} covers it can't be read: {error_words(exc)}") from None

    async def stands_alone(self, namespace: str, target: str) -> str | None:
        """Why a change to this workload would not last or not arrive, or None. For every change to the workload itself."""
        try:
            obj = await self._workload(namespace, target)
            owned(obj, namespace, target)
            unsettled(kinds.split(target)[0], obj)
        except WontStick as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - the dry run says what is wrong
            logger.info("cannot look at %s: %s", kinds.where(namespace, target), error_words(exc))
        return await self._on_a_timer(namespace, target)

    async def _on_a_timer(self, namespace: str, target: str) -> str | None:
        """A change made with ``sniffdog try`` goes back by itself soon. Its timer only writes where nobody has changed anything since: a
        fix on top of it would keep it from ever going back. Where timers can't be read nothing is said, as they look for themselves."""
        if self._batch is None:
            return None
        try:
            timers = await self._listed(self._batch.list_namespaced_cron_job, namespace)
        except Exception as exc:  # noqa: BLE001
            logger.info("cannot look for undo timers in %s: %s", namespace, error_words(exc))
            return None
        for t in timers:
            meta, spec = t.get("metadata") or {}, t.get("spec") or {}
            notes, change = meta.get("annotations") or {}, (meta.get("labels") or {}).get(undo.UNDO_LABEL)
            if (change and notes.get("sniffdog.io/command") and notes.get("sniffdog.io/target") == "/".join(kinds.split(target))
                    and not spec.get("suspend") and not meta.get("deletionTimestamp")):
                now = await self.cluster_time()
                at = undo.cron_moment(spec.get("schedule") or "", now)
                if at is not None and at < now - 900:  # it could not do its work, and nobody has cleared it away
                    continue
                when = f" at {_dt.datetime.fromtimestamp(at, _dt.timezone.utc):%H:%M} UTC" if at is not None else ""
                return (f"its last change goes back by itself{when} ({change}), and a fix on top of it would keep it from doing so: keep "
                        f"that change or undo it first, with `sniffdog try keep {change}` or `sniffdog try undo {change}`")
        return None

    async def _disks_at_stake(self, action) -> str:
        """Why the number of pods of a set is not changed here, or "": its setting deletes the disks of the pods that go, now or when
        the change is rolled back, and nothing brings back what was on them."""
        from .executors import _api_dict

        ns = action.namespace
        try:
            obj = await self._workload(ns, action.target)
        except Exception:  # noqa: BLE001 - that it can't be read is said where the change is made
            return ""
        wanted = _number_wanted(action, obj)
        why = (f"because its setting {volumes.SCALED} is Delete, and no rollback brings back what is on a disk. Set {volumes.SCALED} in its "
               "persistentVolumeClaimRetentionPolicy to Retain first")
        if went := volumes.gone_with_pods(obj, wanted):
            return f"with fewer pods {kinds.where(ns, action.target)} loses the disks of the others ({undo._listed(went)}), {why}"
        if not volumes.found_by_more(obj, wanted, None):
            return ""
        try:
            known = volumes.claims(_api_dict(await self._call(self._core.list_namespaced_persistent_volume_claim, ns)).get("items") or [])
        except Exception as exc:  # noqa: BLE001 - not allowed to look
            logger.info("cannot see the claims in %s: %s", ns, error_words(exc))
            known = None
        if not (found := volumes.found_by_more(obj, wanted, known)):
            return ""
        return (f"old disks {'may ' if known is None else ''}wait there for the new pods of {kinds.where(ns, action.target)} ({undo._listed(found)}), "
                f"and a rollback would delete them, {why}")

    async def scaled_by(self, action) -> str | None:
        """Why the number of pods this action sets would not last, or can't go back without a loss, or None. Where autoscalers can't
        be read, nothing is said."""
        ns, (kind, name) = action.namespace, kinds.split(action.target)
        if kind == kinds.STATEFULSET and (why := await self._disks_at_stake(action)):
            return why
        if kind not in SCALES or self._autoscaling is None:
            return None
        try:
            found = _scaled_by(kind, name, await self._listed(self._autoscaling.list_namespaced_horizontal_pod_autoscaler, ns))
            if not found:
                return None
            wanted = action.params.get("replicas")
            if wanted is None:
                wanted = _number_wanted(action, await self._workload(ns, action.target))
        except Exception as exc:  # noqa: BLE001 - not allowed to look
            logger.info("cannot tell whether %s is autoscaled: %s", kinds.where(ns, action.target), error_words(exc))
            return None
        found[0].setdefault("metadata", {}).setdefault("namespace", ns)
        return number_is_not_ours(found[0], kinds.where(ns, action.target), wanted)

    async def plan_part(self, namespace: str, target: str, wanted: int, change=None) -> Plan:
        """Which of its pods would get a change first. Raises ``NoPart`` or ``WontStick`` with the reason. ``change`` makes the new
        pod template from the old one."""
        from . import kube

        kind, name = kinds.split(target)
        needs = [("create", "pods/eviction")]
        if kind == kinds.STATEFULSET:  # its stuck pod, see part_is_back
            needs.append(("delete", "pods"))
        for verb, what in needs if self._api is not None else ():
            if await self._call(kube.can_i, self._api, verb, what, "", namespace) is False:
                raise WontStick(f"a test on some of its pods restarts them one by one, and your account may not {verb} {what} in "
                                f"{namespace}")
        seen = await self._survey(namespace, target)
        out = plan(kind, seen["obj"], seen["pods"], seen["nodes"], wanted)
        autoscaled(kind, name, seen["autoscalers"])
        fits, _ = budgeted(kind, seen["obj"], seen["budgets"], out.size, out.of)
        if fits < out.size:
            out = plan(kind, seen["obj"], seen["pods"], seen["nodes"], fits)
        out.stays = change is not None and self._can_stay(kind, name, seen, change)
        return out

    @staticmethod
    def _can_stay(kind: str, name: str, seen: dict, change) -> bool:
        """Whether a part that helped can wait there to be shipped. Not a DaemonSet's: a node that joins, or a pod that starts again,
        would get the change as well. Not a Deployment's that something may scale. And not where the next deploy would make it
        unclear whose setting it is."""
        if kind == kinds.DAEMONSET or not fixed_size(kind, name, seen["autoscalers"]):
            return False
        try:
            return clear_whose(seen["obj"], change(copy.deepcopy(seen["obj"]["spec"]["template"])))
        except (KeyError, TypeError, ValueError):  # it does not fit: the dry run says so
            return False

    def _undo_clients(self) -> undo.Clients:
        from . import kube

        def version() -> str:
            return str(kube.get_json(self._api, "/version").get("gitVersion") or "") if self._api is not None else ""

        return undo.Clients(apps=self._apps, core=self._core, batch=self._batch, rbac=self._rbac, version=version, api=self._api)

    async def goes_back_alone(self, namespace: str, target: str) -> tuple[bool, str]:
        """Whether a timer in the cluster can put a part back without this machine, as far as can be asked beforehand, and what is
        missing. Before anything is changed it has to show it, too (``timer_runs``)."""
        if self._batch is None or self._rbac is None:
            return False, "no access to create Jobs and Roles"
        clients = self._undo_clients()
        template = (await self._workload(namespace, target))["spec"]["template"]

        def ask() -> tuple[bool | None, str]:
            may, why = undo.may_arm(clients, namespace)
            if may is False or clients.api is None:
                return may, why
            image = undo.kubectl_image(clients.version())
            why = undo.not_let_in(clients, namespace, image, undo.where_it_runs(clients, namespace, image, [template]))
            return not why, why

        may, why = await self._call(ask)
        return may is not False, why

    # ── on the way up ────────────────────────────────────────────────────

    async def prepare_part(self, namespace: str, target: str, approved: dict, change, *, mark: str, timer: str, until) -> dict:
        """The record of a part: what it was, what it becomes as the server will store it, and which pods. ``approved`` is
        the plan a person said yes to, ``change`` makes the new pod template from the old one, ``mark`` says whose test it is
        and ``until`` when it is over for certain, given how long one of its pods may take. Nothing is written."""
        kind, name = kinds.split(target)
        seen = await self._survey(namespace, target)
        obj = seen["obj"]
        fresh = plan(kind, obj, seen["pods"], seen["nodes"], approved["size"])
        if fresh.of != approved["of"] or fresh.size != approved["size"]:
            raise WontStick(f"it runs {fresh.of} pods now, not {approved['of']} as when this was approved: submit the fix again")
        if kind == kinds.DAEMONSET:  # the nodes a person said yes to, not others
            fresh.changed, fresh.unchanged = list(approved["changed"]), list(approved["unchanged"])
            here = {(p.get("spec") or {}).get("nodeName") for p in seen["pods"]}
            if missing := [n for n in [*fresh.changed, *fresh.unchanged] if n not in here]:
                raise WontStick(f"no pod of it runs on {', '.join(missing)} any more, as when this was approved: submit the fix again")
        autoscaled(kind, name, seen["autoscalers"])
        fits, budget = budgeted(kind, obj, seen["budgets"], fresh.size, fresh.of)
        if fits < fresh.size:
            raise WontStick(f"its PodDisruptionBudget {budget} lets fewer of its pods go at once now than when this was approved: "
                            "submit the fix again")
        fresh.stays = approved.get("stays", True) and self._can_stay(kind, name, seen, change)  # never longer than was said
        patience = 300.0 + kinds.starts_within(obj)
        mark = mark_text(mark, fresh.size, fresh.of, await self.cluster_time(until(patience)))
        template = change(copy.deepcopy(obj["spec"]["template"]))
        stored = await self._raw(namespace, target, begin_patch(kind, obj, template, mark), dry_run=True)
        fields = held_fields(kind, obj)
        record = {
            "cluster": await self._cluster(), "applied": (applied := (obj["metadata"].get("annotations") or {}).get(APPLIED)),
            "named": bool(applied) and named_in(_file(applied), obj["spec"]["template"], template),
            "owners": obj["metadata"].get("managedFields"),
            "kind": kind, "name": name, "uid": obj["metadata"]["uid"], "plan": fresh.to_dict(), "timer": timer, "mark": mark,
            "selector": kinds.selector_text(obj), "revision": revision_of(kind, seen["pods"][0]),
            "was": {"template": obj["spec"]["template"], "fields": fields_before(kind, obj)},
            "now": {"template": stored["spec"]["template"], "fields": {k: stored["spec"].get(k) for k in fields}},
            "born": {_name(p): {"uid": p["metadata"].get("uid"), "node": (p.get("spec") or {}).get("nodeName")}
                     for p in alive(seen["pods"])},
            "steps": [BESIDE, CHANGED] if kind == kinds.DAEMONSET else [CHANGED, BESIDE],
            "pods": {CHANGED: [], BESIDE: []},  # {"pod", "was", "uid"}: its name now, and the pod it took the place of
            "patience": patience, "settles": float((obj["spec"].get("minReadySeconds")) or 0)}
        if record["now"]["template"] == record["was"]["template"]:
            raise WontStick("the change leaves its pods as they are: there is nothing to test")
        # the way back is checked before the first step, like every undo
        await self._raw(namespace, target, begin_patch(kind, obj, obj["spec"]["template"], mark), dry_run=True)
        return record

    async def arm_part(self, namespace: str, record: dict, deadline: float) -> tuple[bool, str]:
        """Start the clock in the cluster that puts the part back, before anything is changed. ``deadline`` is by this machine's
        clock, and the timer goes by the cluster's: a minute that is over there already would come again in a year."""
        from . import kube

        clients, deadline = self._undo_clients(), await self.cluster_time(deadline)

        def arm():
            image, api, place, ways = undo.kubectl_image(clients.version()), clients.api, {}, (False,)
            if api is not None:
                place = undo.where_it_runs(clients, namespace, image, [record["was"]["template"]])
                ways = (True, False) if kube.can_i(api, "create", "secrets", "", namespace) else ways
            for sealed in ways:
                record["place"] = {**place, "sealed": sealed}
                bodies = timer_bodies(record, namespace, deadline, image)
                labels = bodies[0][1]["metadata"]["labels"]
                trial = undo.check_job(record["timer"], namespace, trial_steps(record, namespace), image, labels,
                                       f"{timer_base(record['timer'])}-snapshot", record["place"])
                made = undo.make_timer(clients, record["timer"], namespace, [*bodies, ("Job", trial)], owned=True)
                if made[0] or "secret" not in made[1].lower():
                    break
            return made

        armed, why, made = await self._call(arm)
        if armed:
            record["owner"] = made[0]
        return armed, why

    async def timer_runs(self, namespace: str, record: dict, waited: float) -> tuple[str, str]:
        """(state, why not) of the timer's trial: whether it has shown that it can run in this cluster (``undo.rehearsal``)."""
        return await self._call(undo.rehearsal, self._undo_clients(), namespace, record["timer"], waited)

    async def _wrote(self, namespace: str, record: dict, ops: list[dict]) -> bool:
        """Write to the workload if it is still as these operations expect it. False when it is not: then the next look says why."""
        try:
            await self._raw(namespace, kinds.target(record["kind"], record["name"]), ops)
            return True
        except Exception as exc:
            if getattr(exc, "status", None) not in (409, 422):
                raise
            logger.info("%s has moved on, nothing was written: %s", record["name"], error_words(exc))
            return False

    async def _begin(self, namespace: str, record: dict) -> bool:
        """Write the change and its hold, if the workload is still what the record was made of."""
        target = kinds.target(record["kind"], record["name"])
        obj = await self._raw(namespace, target)
        if obj["spec"]["template"] == record["now"]["template"] and _marked(record, obj):
            return True  # written already, and the answer was lost
        if obj["metadata"]["uid"] != record["uid"] or record["was"] != {
                "template": obj["spec"]["template"], "fields": fields_before(record["kind"], obj)}:
            raise WontStick(f"{kinds.where(namespace, target)} was changed by someone else in the meantime")
        return await self._wrote(namespace, record, begin_patch(record["kind"], obj, record["now"]["template"], record["mark"]))

    async def _pause(self, namespace: str, record: dict) -> bool:
        """A Deployment's part is up: from now on it is held by a pause."""
        obj = await self._raw(namespace, kinds.target(record["kind"], record["name"]))
        return bool(obj["spec"].get("paused")) or await self._wrote(namespace, record, pause_patch(record))

    async def advance_part(self, namespace: str, record: dict) -> bool:
        """One look at a part on its way up, and the next step when the one before is through. True once both groups run.
        ``record`` is brought up to date; under "waits" it says what no pod may go for, if that is so."""
        target = kinds.target(record["kind"], record["name"])
        record["waits"] = ""
        while record["steps"]:
            step = record["steps"][0]
            if step == CHANGED and not record.get("begun"):
                obj = await self._workload(namespace, target)
                pods = alive(await self._pods(namespace, obj))
                if not self._all_up(record, pods, await self.cluster_time()):
                    return False
                if record["kind"] != kinds.DAEMONSET and not await self._let_go(namespace, record, pods[0]):
                    return False
                if not await self._begin(namespace, record):
                    return False
                record["begun"] = True
            obj = await self._workload(namespace, target)
            if ((obj.get("status") or {}).get("observedGeneration") or 0) < (obj["metadata"].get("generation") or 0):
                return False  # its controller has not looked yet: a pod that goes now would come back as it was
            through = await self._step(namespace, record, step, alive(await self._pods(namespace, obj)))
            await self._aim(namespace, record)
            if not through:
                return False
            if step == CHANGED and record["kind"] == kinds.DEPLOYMENT and not await self._pause(namespace, record):
                return False
            record["steps"].pop(0)
        return True

    @staticmethod
    def _all_up(record: dict, pods: list[dict], now: float) -> bool:
        """Whether every pod is there, and up for as long as its owner wants to see before it counts. Only then may one go: never
        two at once."""
        waits = record["settles"]
        return len(pods) == record["plan"]["of"] and all(
            kinds.is_ready(p) and (not waits or now - kinds.unready_since(p) >= waits) for p in pods)

    async def _step(self, namespace: str, record: dict, step: str, pods: list[dict]) -> bool:
        """Whether one of the two groups is complete and ready; if not, whatever brings it closer, once all pods are up again.
        The controllers of a StatefulSet and a Deployment replace the pods that get the change, as many as they are told they
        may; all others are taken away from here."""
        kind, size = record["kind"], record["plan"]["size" if step == CHANGED else "beside"]
        before = {p["uid"] for p in record["born"].values()}
        # started since the test began, with the change or without it
        here = [p for p in pods if p["metadata"].get("uid") not in before
                and (revision_of(kind, p) != record["revision"]) == (step == CHANGED)]
        if step == CHANGED and here:
            record.setdefault("became", revision_of(kind, here[0]))
        if sum(map(kinds.is_ready, here)) >= size:
            record["pods"][step] = sorted(({"pod": _name(p), "was": self._place_of(record, p), "uid": p["metadata"].get("uid")}
                                           for p in here), key=lambda entry: entry["pod"])
            return True
        if not self._all_up(record, pods, await self.cluster_time()):
            return False
        if step == CHANGED and kind != kinds.DAEMONSET:
            if here and await self._let_go(namespace, record, pods[0]):  # its controller doesn't ask, so it is asked here
                await self._wrote(namespace, record, widen_patch(record, len(here) + 1))
            return False
        old = {_name(p): (p.get("spec") or {}).get("nodeName") for p in pods if p["metadata"].get("uid") in before
               and revision_of(kind, p) == record["revision"]}
        if pod := self._next(record, step, old):
            await self._take_away(namespace, record, pod)
        return False

    async def _let_go(self, namespace: str, record: dict, pod: dict) -> bool:
        """Whether the budgets that cover this pod, and so the others like it, let one go now."""
        try:
            budgets = await self._list("a PodDisruptionBudget", self._policy, "list_namespaced_pod_disruption_budget", namespace)
            budgeted(record["kind"], {"spec": {"template": pod}}, budgets, 1, record["plan"]["of"])
            return True
        except WontStick as exc:
            record["waits"] = str(exc)
            return False

    async def _aim(self, namespace: str, record: dict) -> None:
        """Tell the timer which pods run the change, now that one has been seen: it deletes those and no other version's."""
        if record["kind"] != kinds.STATEFULSET or not record.get("became") or record.get("aimed"):
            return
        record["aimed"] = True
        *_, free = timer_jobs(record)
        *steps, _ = timer_steps(record, namespace)[free]

        def aim() -> None:
            job = undo._d(self._batch.read_namespaced_cron_job(free, namespace))
            containers = copy.deepcopy(job["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"])
            for c, args in zip(containers, steps):
                c["args"] = args
            self._batch.patch_namespaced_cron_job(free, namespace, {"spec": {"jobTemplate": {"spec": {"template": {"spec": {
                "initContainers": containers}}}}}})

        try:
            await self._call(aim)
        except Exception as exc:  # noqa: BLE001 - it still takes every version that is not the one from before
            logger.info("could not tell the timer which pods run the change: %s", error_words(exc))

    @staticmethod
    def _place_of(record: dict, pod: dict) -> str:
        """The pod that did this one's work before the test: on the same node of a DaemonSet, of the same name in a
        StatefulSet. A Deployment's pods are all alike, and none is any other's successor."""
        if record["kind"] == kinds.DAEMONSET:
            node = (pod.get("spec") or {}).get("nodeName")
            return next((name for name, p in record["born"].items() if p["node"] == node), "")
        return _name(pod) if record["kind"] == kinds.STATEFULSET else ""

    @staticmethod
    def _next(record: dict, step: str, old: dict[str, str]) -> str | None:
        """The next pod to take away, of those that have run since before the test ({name: node})."""
        if record["kind"] == kinds.DEPLOYMENT:
            return min(old, default=None)
        wanted = record["plan"]["changed" if step == CHANGED else "unchanged"]
        if record["kind"] == kinds.STATEFULSET:
            return next((name for name in wanted if name in old), None)
        return next((name for node in wanted for name, on in old.items() if on == node), None)

    async def _take_away(self, namespace: str, record: dict, pod: str) -> None:
        """Ask for the pod to go, so that its controller starts it again. The request is one a PodDisruptionBudget may turn
        down: then it is asked again at the next look. It is never deleted without having asked."""
        body = {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": pod, "namespace": namespace}}
        try:
            await self._call(self._core.create_namespaced_pod_eviction, pod, namespace, body)
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status", None)
            if status == 429:
                record["waits"] = f"{pod} may not go: {error_words(exc)}"
            elif status in (403, 405):
                raise WontStick(f"your account may not evict pods in {namespace} ({error_words(exc)}), and without that no "
                                "PodDisruptionBudget would be asked") from None
            elif status != 404:  # that one is gone already
                raise

    # ── while it is held ─────────────────────────────────────────────────

    async def look_at_part(self, namespace: str, record: dict) -> dict:
        """What became of a part since. At most one of these is true: ``gone`` (the workload was deleted), ``again`` (and made
        again), ``ours`` (it is as the test left it) and ``back`` (it is as it was before; ``by_timer`` when it is known that the timer in
        the cluster did that). With none of them, somebody has changed it.

        Then ``of``, how many pods it runs now, its ``generation``, and in words: ``more``, pods with the change that nobody
        agreed to; ``lost``, compared pods that are no longer the same ones; and what is wrong with the pods of either group, under
        "changed" and "beside". Raises ``Elsewhere`` on another cluster than the test's."""
        target = kinds.target(record["kind"], record["name"])
        out: dict = {"gone": False, "again": False, "ours": False, "back": False, "by_timer": False, "generation": 0,
                     "of": record["plan"]["of"], "more": [], "lost": [], CHANGED: [], BESIDE: []}
        await self._same_cluster(record)
        try:
            obj = await self._raw(namespace, target)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return {**out, "gone": True}
            raise
        spec, meta = obj["spec"], obj["metadata"]
        if meta["uid"] != record["uid"]:
            return {**out, "again": True}
        listed = await self._pods(namespace, obj)
        pods, wanted = {_name(p): p for p in listed}, kinds.like_deployment(record["kind"], obj)["spec"].get("replicas")
        out |= {"generation": meta.get("generation") or 0, "of": 1 if wanted is None else int(wanted)}
        marked, holds, with_it = _marked(record, obj), _holds(record, obj), spec.get("template") == record["now"]["template"]
        if not record.get("begun") and not marked:  # nothing of the test is on it yet (or it is, and the answer was lost)
            out["ours"] = spec.get("template") == record["was"]["template"] and MARK not in (meta.get("annotations") or {})
            return out
        out["ours"] = marked and holds and with_it
        if record["kind"] == kinds.DEPLOYMENT and not record["steps"]:
            out["ours"] = out["ours"] and bool(spec.get("paused"))  # somebody who resumes it lets the change through to all
        if record["kind"] == kinds.STATEFULSET:  # the part is counted from its end: pods added there have the change too
            out["ours"] = out["ours"] and out["of"] == record["plan"]["of"]
        out["back"] = not holds and spec.get("template") == record["was"]["template"]
        out["by_timer"] = out["back"] and not marked and await self._has_rung(namespace, record)
        out["more"] = self._not_agreed_to(record, alive(listed)) if with_it else []
        for side in (CHANGED, BESIDE):
            for entry in record["pods"][side]:
                pod = pods.get(entry["pod"])
                if pod is None or pod["metadata"].get("deletionTimestamp") or entry.get("uid") not in (None, pod["metadata"].get("uid")):
                    out["lost"].append(entry["pod"])
                elif said := trouble(pod):
                    out[side].append(f"{entry['pod']} {said}")
        return out

    @staticmethod
    def _has_change(record: dict, pod: dict) -> bool:
        """Whether a pod runs the tested change; until one has been seen that does: any version but the one from before."""
        version = revision_of(record["kind"], pod)
        return bool(version) and (version == record["became"] if record.get("became") else version != record["revision"])

    def _not_agreed_to(self, record: dict, pods: list[dict]) -> list[str]:
        """The pods that run the change beyond those a person said yes to: on a node that has joined, or started by themselves."""
        agreed, mine = record["plan"], [p for p in pods if self._has_change(record, p)]
        if record["kind"] == kinds.DEPLOYMENT:  # they are all alike: only how many of them there are was agreed to
            known = {entry["pod"] for entry in record["pods"][CHANGED]}
            return sorted(map(_name, mine), key=lambda n: (n not in known, n))[agreed["size"]:]
        at = _name if record["kind"] == kinds.STATEFULSET else lambda p: (p.get("spec") or {}).get("nodeName")
        return sorted(_name(p) for p in mine if at(p) not in agreed["changed"])

    async def _has_rung(self, namespace: str, record: dict) -> bool:
        """Whether the timer in the cluster has done its work: it takes itself away then. Never a guess."""
        if not record.get("owner"):
            return False  # there was none
        try:
            await self._call(self._batch.read_namespaced_cron_job, f"{timer_base(record['timer'])}-back", namespace)
            return False
        except Exception as exc:  # noqa: BLE001
            return getattr(exc, "status", None) == 404

    async def mark_on(self, namespace: str, target: str) -> str:
        """What a test has left standing on this workload, or ""."""
        return ((await self._raw(namespace, target))["metadata"].get("annotations") or {}).get(MARK) or ""

    async def strip_mark(self, namespace: str, target: str, mark: str) -> None:
        """Take off the mark of a test that is over, and that nobody here knows more about."""
        obj = await self._raw(namespace, target)
        if ((obj["metadata"].get("annotations") or {}).get(MARK)) == mark:
            await self._raw(namespace, target, [_is(obj["metadata"]["uid"]), {"op": "test", "path": _MARK_PATH, "value": mark},
                                                {"op": "remove", "path": _MARK_PATH}])

    def part_fingerprint(self, record: dict) -> str | None:
        """The fingerprint of the pods that run the change, as the server stored them (``workload.pods_version``)."""
        return pods_version(pods_of(record["now"]["template"]))

    async def part_apart(self, namespace: str, record: dict) -> float:
        """By how many seconds the programs of the changed pods began before those of the others (negative: after)."""
        workload = await self._workload(namespace, kinds.target(record["kind"], record["name"]))
        began = {_name(p): at for p in await self._pods(namespace, workload) if (at := running_since(p)) is not None}
        changed, beside = ([began[e["pod"]] for e in record["pods"][side] if e["pod"] in began] for side in (CHANGED, BESIDE))
        return sum(beside) / len(beside) - sum(changed) / len(changed) if changed and beside else 0.0

    async def part_trouble(self, namespace: str, record: dict) -> str:
        """Why a part does not come up: what its pods that are not ready say."""
        try:
            workload = await self._workload(namespace, kinds.target(record["kind"], record["name"]))
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return "it is gone"
            raise
        born = {p["uid"] for p in record["born"].values()}
        said = []
        for p in alive(await self._pods(namespace, workload)):
            if not kinds.is_ready(p):
                same = revision_of(record["kind"], p) == record["revision"]
                kept = p["metadata"].get("uid") in born
                what = "" if kept else ", restarted as it was," if same else ", with the change,"
                said.append(f"{_name(p)}{what} {trouble(p) or 'is not ready'}")
        return "; ".join(said[:3])

    async def reschedule_part(self, namespace: str, record: dict, deadline: float) -> bool:
        clients = self._undo_clients()

        def move() -> bool:
            return all([undo.reschedule(clients, namespace, [job], deadline + after) for job, after in timer_jobs(record).items()])

        return await self._call(move)

    async def disarm_part(self, namespace: str, record: dict) -> None:
        await self._call(undo.disarm, self._undo_clients(), namespace, record["timer"])

    async def guard_part(self, namespace: str, record: dict, generation: int, lasts: float) -> None:
        """From here on nobody on this side looks: let the cluster end the hold when somebody else changes the workload."""
        clients, now = self._undo_clients(), await self.cluster_time()

        def arm():
            image = undo.kubectl_image(clients.version())
            clients.batch.create_namespaced_cron_job(namespace, guard_body(record, namespace, generation, lasts, now, image))

        await self._call(arm)

    async def unguard_part(self, namespace: str, record: dict) -> None:
        """Before the workload is written from here: the guard would take that for somebody else's change."""
        try:
            await self._call(lambda: self._batch.delete_namespaced_cron_job(guard_name(record), namespace,
                                                                           propagation_policy="Background"))
        except Exception as exc:  # noqa: BLE001 - usually there is none
            if getattr(exc, "status", None) != 404:
                logger.info("could not remove the part's guard: %s", error_words(exc))

    # ── the rest follows, or the part goes back ──────────────────────────

    async def release_part(self, namespace: str, record: dict) -> tuple[bool, str]:
        """Take the hold off: the rest of the pods follow the way the workload's owner has them replaced."""
        target = kinds.target(record["kind"], record["name"])
        obj = await self._raw(namespace, target)
        if obj["metadata"]["uid"] != record["uid"] or obj["spec"].get("template") != record["now"]["template"] \
                or not _holds(record, obj):
            return False, f"{kinds.where(namespace, target)} is not as the test left it"
        await self.unguard_part(namespace, record)
        await self._raw(namespace, target, lift_patch(record))
        rest, whole = record["plan"]["of"] - record["plan"]["size"], kinds.where(namespace, target)
        return True, f"the other {rest} pods of {whole} follow" if rest > 1 else f"the other pod of {whole} follows"

    async def put_part_back(self, namespace: str, record: dict) -> tuple[bool, str, str]:
        """Take everything of this test off the workload, whoever has changed the rest of it. Never over somebody else's version:
        theirs stays. (done, what was done in words, what became of it: "back", "over", "kept", "gone" or "again"; not done: "away" when
        the cluster gave no proper answer and may the next time, "elsewhere", or "stuck")."""
        target = kinds.target(record["kind"], record["name"])
        where = kinds.where(namespace, target)
        try:
            await self._same_cluster(record)
        except Elsewhere as exc:
            return False, str(exc), "elsewhere"
        await self.unguard_part(namespace, record)
        for _ in range(5):
            try:
                obj = await self._raw(namespace, target)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "status", None) == 404:
                    return True, f"{where} is gone, and nothing of the test is left", "gone"
                return False, f"{where} can't be read: {error_words(exc)}", _refused(exc)
            again = obj["metadata"]["uid"] != record["uid"]
            held = _holds(record, obj)
            ops, whose = taken_off(record, obj) if not again or _marked(record, obj) else ([], "theirs")
            loose = "" if held else ". Somebody had taken the hold off, so more of its pods may have run the change for a while"
            words = (f"{where} was made again since, and nothing of the test is on it" if again else
                     f"{where} is back as it was{loose}" if whose == "ours" else
                     f"{where} is as it was" + (": somebody has put it back, and what was left of the test is off it now" if ops else "")
                     if whose == "before" else
                     f"{where} runs somebody else's version by now, and the tested change is in it: it stays" if whose == "kept" else
                     f"{where} was changed by someone else while the test ran: their version stays, without the tested change")
            state = "again" if again else "back" if whose in ("ours", "before") else "kept" if whose == "kept" else "over"
            if not ops:
                return True, words, state
            try:
                await self._raw(namespace, target, _as_seen(obj, ops))
                await self._give_back(namespace, record)
                return True, words, state
            except Exception as exc:  # noqa: BLE001 - somebody was quicker: look again
                if getattr(exc, "status", None) not in (404, 409, 422):
                    return False, f"{where} could not be put back: {error_words(exc)}", _refused(exc)
        return False, f"{where} kept changing while it was being put back: check it by hand", "stuck"

    async def _give_back(self, namespace: str, record: dict) -> None:
        """The fields to those who had set them (see ``owners_patch``)."""
        target, ops, said = kinds.target(record["kind"], record["name"]), owners_patch(record), ""
        for _ in range(4 if ops else 0):
            try:
                await self._raw(namespace, target, ops)
                return
            except Exception as exc:  # noqa: BLE001 - it runs what it did, and that is what counts
                said = error_words(exc)
                if getattr(exc, "status", None) not in (409, 422):
                    break
            try:  # somebody else has changed something, too: their list is the newer one
                now = (await self._raw(namespace, target))["metadata"].get("managedFields") or []
            except Exception as exc:  # noqa: BLE001
                said = error_words(exc)
                break
            if (left := _without_us(record, now)) in ([], now):
                return
            ops = [_is(record["uid"]), {"op": "test", "path": _OWNERS_PATH, "value": now},
                   {"op": "replace", "path": _OWNERS_PATH, "value": left}]
        if ops:
            logger.warning("could not write down again who had set the fields of %s: %s", record["name"], said)

    async def part_is_back(self, namespace: str, record: dict) -> bool:
        """Whether no pod runs the change any more and all are ready. A broken pod that has the change keeps its StatefulSet
        waiting, whichever version comes next, so it is taken out of the way; no other pod is touched. Where the workload is gone,
        or runs somebody else's version by now, that is all there is to see through: the rollout is theirs."""
        target = kinds.target(record["kind"], record["name"])
        try:
            obj = await self._raw(namespace, target)
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                return True
            raise
        if obj["metadata"]["uid"] != record["uid"]:
            return True
        pods, ordered = await self._pods(namespace, obj), record["kind"] == kinds.STATEFULSET
        broken = {_name(p) for p in pods if ordered and self._has_change(record, p) and not kinds.is_ready(p)}
        for name in [n for n in kinds.in_the_way(obj, pods, 0.0) if n in broken][:1] if broken else ():
            await self._call(self._core.delete_namespaced_pod, name, namespace)
        if obj["spec"].get("template") != record["was"]["template"]:
            return not broken
        return bool(pods) and all(kinds.is_ready(p) and revision_of(record["kind"], p) == record["revision"] for p in pods)


def _refused(exc: Exception) -> str:
    """Whether the cluster said no ("stuck"), or only did not answer properly ("away")."""
    status = getattr(exc, "status", None)
    return "stuck" if isinstance(status, int) and 400 <= status < 500 and status != 429 else "away"


def _holds(record: dict, obj: dict) -> bool:
    """Whether the change is still held on its part."""
    spec = obj["spec"]
    return _held_there(record, spec) and (
        record["kind"] != kinds.DEPLOYMENT or bool(spec.get("paused")) or spec.get("minReadySeconds") == HOLD_READY)


def running_since(pod: dict) -> float | None:
    """When the last of a pod's containers began to run."""
    at = [_dt.datetime.fromisoformat(str(c["state"]["running"]["startedAt"]).replace("Z", "+00:00")).timestamp()
          for c in (pod.get("status") or {}).get("containerStatuses") or []
          if ((c.get("state") or {}).get("running") or {}).get("startedAt")]
    return max(at, default=None)


def trouble(pod: dict) -> str:
    """What is wrong with a pod, in Kubernetes' own word for it; "" when nothing is."""
    for c in (pod.get("status") or {}).get("containerStatuses") or []:
        reason = ((c.get("state") or {}).get("waiting") or {}).get("reason") or ""
        if reason in undo.STUCK:
            return f"is in {reason}"
    for cond in (pod.get("status") or {}).get("conditions") or []:
        if cond.get("type") == "PodScheduled" and cond.get("reason") == "Unschedulable":
            return "can't be scheduled"
    return ""


