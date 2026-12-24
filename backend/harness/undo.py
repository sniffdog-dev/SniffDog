"""The undo timer: any change to a Deployment reverts by itself unless a person keeps it.

Network engineers have ``commit confirmed``; Kubernetes has nothing like it. ``sniffdog try -- <command>``
runs any command, compares the namespace's Deployments before and after, and arms an undo for what changed.

Two timers guard every change, so the undo still happens when the laptop closes:

* in the terminal, which watches the rollout and the metrics and undoes at once when the change is unhealthy;
* in the cluster (a dead man's switch): a CronJob per changed Deployment, scheduled for the minute after the
  deadline, running the official kubectl image under a ServiceAccount that can touch only those Deployments.
  Its last step deletes its own CronJob, so it can never fire again. ``keep`` and ``undo`` delete it sooner.

Everything here works on API-shaped dicts (camelCase) and takes its clients as arguments, so it is testable
without a cluster. Nothing here prints; the CLI decides what a person sees.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shlex
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import kinds
from .workload import is_copy

UNDO_LABEL = "sniffdog.io/undo"
PART_LABEL = "sniffdog.io/undo-part"  # on what belongs to a timer and undoes nothing itself: its keeper and its rehearsal
REVISION = "deployment.kubernetes.io/revision"
MANAGED = {"app.kubernetes.io/managed-by": "sniffdog"}

# status of a change, as stored and shown
ARMED, KEPT, UNDONE, AUTO_UNDONE, EXPIRED, FAILED, NO_CHANGE = (
    "armed", "kept", "undone", "auto_undone", "expired", "failed", "no_change")
FINISHED = {KEPT, UNDONE, AUTO_UNDONE, EXPIRED, FAILED, NO_CHANGE}

MIN_SECONDS, MAX_SECONDS, DEFAULT_SECONDS = 60, 24 * 3600, 600
CATCH_UP = 7200  # seconds after its time in which an undo still starts, if the cluster was busy with itself
CLEARED_AFTER = CATCH_UP + 3600  # seconds after its time: then the cluster clears a timer away itself, whatever became of everybody
A_WEEK = 7 * 24 * 3600
EXTEND_SECONDS = 300

# a new pod stuck in one of these for this long is a broken change, not a slow start
STUCK = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "RunContainerError",
         "CreateContainerError", "InvalidImageName"}
STUCK_SECONDS = 45.0

# a metric is "clearly worse" when it is this much worse than before, by at least the floor, this many times running
WORSE_RATIO = 0.20
WORSE_FLOOR = {"error_rate": 1.0, "p99_latency": 50.0}  # percentage points; milliseconds
WORSE_READINGS = 3
WATCHED_METRICS = ("error_rate", "p99_latency")


# ── durations, ids, commands ──────────────────────────────────────────────────

def parse_duration(text: str, *, low: int = MIN_SECONDS, high: int = MAX_SECONDS) -> int:
    """`90s`, `10m`, `2h`, `1h30m`, `7d` → seconds, within [low, high]. Raises ValueError with a sentence."""
    t = (text or "").strip().lower().replace(" ", "")
    parts = re.findall(r"(\d+(?:\.\d+)?)([smhd])", t)
    if not t or not parts or "".join(n + u for n, u in parts) != t:
        raise ValueError(f"'{text}' is not a duration: use something like 90s, 10m, 2h or 7d")
    total = int(sum(float(n) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[u] for n, u in parts))
    if not low <= total <= high:
        raise ValueError(f"'{text}' is out of range: use {human_duration(low)} to {human_duration(high)}")
    return total


def human_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s >= 3600:
        h, m = divmod(s // 60, 60)
        return f"{h}h" + (f"{m}m" if m else "")
    if s >= 60:
        m, r = divmod(s, 60)
        return f"{m}m" + (f"{r}s" if r else "")
    return f"{s}s"


def clock_left(seconds: float) -> str:
    """`6:12`, or `1:02:03` past an hour: how a countdown reads."""
    s = max(0, int(seconds))
    h, rest = divmod(s, 3600)
    m, r = divmod(rest, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m}:{r:02d}"


def new_id() -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i: ids are read aloud and typed at 3am
    return "ch_" + "".join(secrets.choice(alphabet) for _ in range(6))


_ASSIGN = re.compile(r"^([^\s=!<>?]+)=(?!=)(.*)$", re.S)
_IMAGE = re.compile(r"[\w./:@-]+")
_PATCH_FLAGS = ("-p", "--patch", "--overrides")
_SCRIPTS = {"sh": "c", "bash": "c", "ash": "c", "dash": "c", "zsh": "c", "ksh": "c", "pwsh": "", "powershell": "", "cmd": ""}
# what of a patch may be shown: enough to recognise it, never a value somebody made up
_PLAIN_FIELDS = frozenset(
    "op path from name kind type image replicas cpu memory ephemeral-storage maxSurge maxUnavailable port targetPort containerPort "
    "nodePort protocol minReplicas maxReplicas averageUtilization imagePullPolicy namespace".split())
_FREE_TEXT = frozenset("data stringData binaryData annotations labels args command env".split())


def _mask_patch(text: str) -> str:
    """A patch with its shape, its images, names and numbers; every other value is hidden, whatever it is called."""
    import yaml

    try:
        patch = yaml.safe_load(text)
    except yaml.YAMLError:
        patch = None
    if not isinstance(patch, (dict, list)):
        return "…"

    def hide(value, key: str = "", free: str = ""):  # free: the field above it that holds anything at all
        if isinstance(value, dict):
            if "op" in value and "path" in value:  # one step of a JSON patch: its value is what the path says
                *way, last = str(value["path"]).strip("/").split("/")
                under = next((p for p in (*way, last) if p in _FREE_TEXT), "")
                return {k: hide(v, last if k == "value" else k, under if k == "value" else "") for k, v in value.items()}
            return {k: hide(v, str(k), free or (k if k in _FREE_TEXT else "")) for k, v in value.items()}
        if isinstance(value, list):
            return [hide(v, key, free) for v in value]
        plain = isinstance(value, (bool, int, float)) or key in _PLAIN_FIELDS
        return value if value is None or (free == "env" and key == "name" or not free and plain) else "…"

    return json.dumps(hide(patch), separators=(",", ":"), ensure_ascii=False, default=str)


def _mask_script(text: str) -> str:
    """A script with every value hidden that it assigns, sets or patches."""
    from .masking import mask_text

    word = r"""(?:"(?:[^"\\]|\\.)*"|'[^']*'|[^\s"';&|])+"""
    text = re.sub(rf"(?<!\S)(-p|--patch|--overrides)([ =]?)({word})", r"\1\2…", text)
    text = re.sub(rf"""((?:^|[\s"'])[^\s"'=;&|]+(?: [^\s"'=;&|]+)?)=(?![=~])({word})""", r"\1=…", text)
    return mask_text(text)


def mask_command(argv: list[str]) -> str:
    """The command as a person would read it. A value that somebody typed in is never shown: those of NAME=value (env, --set,
    --from-literal, labels), those of a patch, and whatever a flag's name says is secret."""
    from .masking import MARK, mask_args

    program = _basename(argv[0]) if argv else ""
    known = [t.replace(MARK, "…") for t in mask_args([program, *argv[1:]], program)]
    images = program == "kubectl" and any(a == "set" and b == "image" for a, b in zip(argv, argv[1:]))
    out = []
    for i, tok in enumerate(argv):
        before = argv[i - 1] if i else ""
        flag, eq, rest = tok.partition("=")
        if i and program in _SCRIPTS and before.startswith(("-", "/")) and before.lower().endswith(("c", "command")):
            tok = _mask_script(tok)
        elif before in _PATCH_FLAGS and program != "helm":
            tok = _mask_patch(tok)
        elif eq and flag in _PATCH_FLAGS:
            tok = f"{flag}={_mask_patch(rest)}"
        elif tok.startswith("-p") and tok[2:3] in ("{", "[") and program == "kubectl":
            tok = "-p" + _mask_patch(tok[2:])
        elif tok.startswith("-"):
            tok = f"{flag}={rest.split('=', 1)[0]}=…" if eq and "=" in rest else known[i]  # --from-literal=KEY=value
        elif i and "://" not in flag and (m := _ASSIGN.match(tok)):
            if not (images and _IMAGE.fullmatch(m.group(2))):
                tok = f"{m.group(1)}=…"
        elif i:
            tok = re.sub(r"(\?)\S+", r"\1…", known[i]) if "://" in tok else known[i]
        out.append(tok if re.fullmatch(r"[\w@%+=:,./…-]+", tok) else shlex.quote(tok))
    return " ".join(out)


def _basename(program: str) -> str:
    return re.split(r"[\\/]", program)[-1].lower().removesuffix(".exe")


def command_target(argv: list[str]) -> dict:
    """What a wrapped command says about where it runs: namespace, context, and whether it is Helm."""
    ns = ctx = None
    for i, tok in enumerate(argv):
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if tok in ("-n", "--namespace"):
            ns = nxt
        elif tok.startswith("--namespace="):
            ns = tok.split("=", 1)[1]
        elif tok.startswith("-n") and len(tok) > 2 and not tok.startswith("--"):
            ns = tok[2:]
        elif tok == "--context":
            ctx = nxt
        elif tok.startswith(("--context=", "--kube-context=")):
            ctx = tok.split("=", 1)[1]
        elif tok == "--kube-context":  # helm's spelling
            ctx = nxt
    prog = _basename(argv[0]) if argv else ""
    return {"namespace": ns, "context": ctx, "helm": prog == "helm" or "helm" in [a.lower() for a in argv[:3]],
            "all_namespaces": any(a in ("-A", "--all-namespaces") for a in argv)}


# ── what changed ──────────────────────────────────────────────────────────────

def _strip_template(template: dict) -> dict:
    """A pod template as it should compare: without the hash label a ReplicaSet adds."""
    t = copy.deepcopy(template or {})
    labels = (t.get("metadata") or {}).get("labels") or {}
    labels.pop("pod-template-hash", None)
    return t


def _template_print(template: dict) -> str:
    plain = json.dumps(_strip_template(template), sort_keys=True, default=str)
    return hashlib.sha256(plain.encode()).hexdigest()[:16]


# what the server or a controller writes on its own: a difference there is not somebody's edit
_WRITTEN_BY_THE_CLUSTER = frozenset({
    "deployment.kubernetes.io/revision", "deprecated.daemonset.template.generation",
    "control-plane.alpha.kubernetes.io/leader", "cloud.google.com/neg-status",
    "metallb.universe.tf/ip-allocated-from-pool", "metallb.io/ip-allocated-from-pool",
    "service.kubernetes.io/load-balancer-cleanup"})  # the last one is a finalizer


def editable(obj: dict) -> dict:
    """Everything of an object that a person could have edited: all of it but its status and what the server and
    controllers write into its metadata."""
    meta = obj.get("metadata") or {}
    return {**{k: v for k, v in obj.items() if k not in ("status", "metadata", "apiVersion", "kind")},
            "labels": meta.get("labels") or {},
            "annotations": {k: v for k, v in (meta.get("annotations") or {}).items()
                            if k not in _WRITTEN_BY_THE_CLUSTER},
            "owners": meta.get("ownerReferences") or [],
            "finalizers": [f for f in meta.get("finalizers") or [] if f not in _WRITTEN_BY_THE_CLUSTER]}


def _state(obj: dict) -> str:
    return _print(editable(obj))


def _print(value) -> str:
    """A fingerprint of a value; "" where there is none."""
    if value is _GONE:
        return ""
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ── an object in parts, each of which can go back for itself ──────────────────

_GONE = object()  # there is no such part
TEMPLATE, REPLICAS = "/spec/template", "/spec/replicas"
LAST_APPLIED = "/metadata/annotations/kubectl.kubernetes.io~1last-applied-configuration"  # kubectl's own note for its next apply


def _pointer(*keys: str) -> str:
    return "/" + "/".join(k.replace("~", "~0").replace("/", "~1") for k in keys)


def _keys(pointer: str) -> list[str]:
    return [k.replace("~1", "/").replace("~0", "~") for k in pointer.strip("/").split("/")]


def parts_of(obj: dict) -> dict[str, Any]:
    """Every field of its spec, every key of its data, every label and every annotation, by JSON pointer; not what the cluster
    writes itself."""
    meta = obj.get("metadata") or {}
    out = {_pointer(group, k): v for group in ("spec", "data", "binaryData") for k, v in (obj.get(group) or {}).items()}
    if "immutable" in obj:
        out["/immutable"] = obj["immutable"]
    for group in ("labels", "annotations"):
        out.update({_pointer("metadata", group, k): v for k, v in (meta.get(group) or {}).items()
                    if k not in _WRITTEN_BY_THE_CLUSTER})
    return out


def _at(obj: dict, pointer: str):
    for key in _keys(pointer):
        if not isinstance(obj, dict) or key not in obj:
            return _GONE
        obj = obj[key]
    return obj


def _put_at(obj: dict, pointer: str, value) -> None:
    *parents, last = _keys(pointer)
    for key in parents:
        if not isinstance(obj.get(key), dict):
            obj[key] = {}
        obj = obj[key]
    if value is _GONE:
        obj.pop(last, None)
    else:
        obj[last] = copy.deepcopy(value)


def _part_name(pointer: str) -> str:
    """A part as a person calls it."""
    first, second, *rest = _keys(pointer)
    if first == "metadata":
        return f"{'label' if second == 'labels' else 'annotation'} {'/'.join(rest)}"
    return {"template": "pod template"}.get(second, second)


def describe_parts(was: dict, now: dict, pointers) -> list[str]:
    """What changed in these parts, in a few words each; labels and annotations by name, never by value."""
    words = []
    for p in sorted(pointers):
        a, b, name = was.get(p, _GONE), now.get(p, _GONE), _part_name(p)
        if p == "/spec/paused":
            words.append("paused" if b is True else "resumed")
        elif p == "/spec/strategy" and (a or {}) is not _GONE and isinstance(b, dict) and isinstance(a, dict) and a.get("type") != b.get("type"):
            words.append(f"strategy {a.get('type')} → {b.get('type')}")
        elif p.startswith("/spec/") and all(isinstance(x, (int, float, str)) for x in (a, b)):
            words.append(f"{name} {a} → {b}")
        else:
            words.append(f"{name} {'added' if a is _GONE else 'removed' if b is _GONE else 'changed'}")
    return words


def _owners_of(obj: dict) -> list | None:
    """Who owns which field, where server-side apply is in use: a restore would take fields away from their owner, and the owner's
    next apply would be refused as a conflict."""
    fields = (obj.get("metadata") or {}).get("managedFields") or []
    return copy.deepcopy(fields) if any(f.get("operation") == "Apply" for f in fields) else None


def snapshot_entry(dep: dict) -> dict:
    meta, spec = dep.get("metadata") or {}, dep.get("spec") or {}
    return {
        "name": meta.get("name", ""),
        "uid": meta.get("uid", ""),
        "state": _state(dep),
        "generation": meta.get("generation"),
        "revision": str((meta.get("annotations") or {}).get(REVISION) or ""),
        "replicas": spec.get("replicas"),
        "template": _strip_template(spec.get("template") or {}),
        # what it takes to recreate it if the command deletes it
        "labels": dict(meta.get("labels") or {}),
        "annotations": {k: v for k, v in (meta.get("annotations") or {}).items()
                        if k != REVISION and not k.startswith("kubectl.kubernetes.io/last-applied")},
        "spec": {k: copy.deepcopy(v) for k, v in spec.items() if k != "template"},
        "object": clean_object("deployment", dep),
        **({"owned_by": owners} if (owners := _owners_of(dep)) else {}),
    }


def snapshot(deployments: list[dict]) -> dict[str, dict]:
    """Without the copies that a test of ours makes and takes away meanwhile: they are nobody's change, and an undo that made one of
    them again would put a pod of a finished test into the live traffic."""
    return {e["name"]: e for e in (snapshot_entry(d) for d in deployments if not is_copy(d)) if e["name"]}


@dataclass
class Change:
    name: str
    kind: str  # deployments: template | replicas | both | settings | created | deleted; other kinds: changed | created | deleted
    words: list[str]  # what changed, for a person, with no env values
    before: dict | None = None  # the snapshot entry before the command (None when it was created)
    after_revision: str = ""
    resource: str = "deployment"  # deployment | statefulset | daemonset | configmap | service | hpa
    after_print: str = ""  # fingerprint right after the command (a Deployment's: its pod template): "changed since?"
    after_replicas: int | None = None  # a Deployment's replicas right after the command
    after_state: str = ""  # everything a person could have edited, as it was right after the command
    after_uid: str = ""  # which object that was: one made again under the same name is another
    after_parts: dict = field(default_factory=dict)  # a Deployment's changed parts: pointer -> fingerprint right after the command

    @property
    def template_changed(self) -> bool:
        return self.kind in ("template", "both")

    @property
    def replicas_changed(self) -> bool:
        return self.kind in ("replicas", "both")

    @property
    def parts(self) -> list[str]:
        """The parts of a Deployment that the command changed."""
        return list(self.after_parts) or [TEMPLATE] * self.template_changed + [REPLICAS] * self.replicas_changed

    def as_left(self, pointer: str, value) -> bool | None:
        """Whether a part still is what the command left; None when the record can't say."""
        if pointer in self.after_parts:
            return _print(value) == self.after_parts[pointer]
        if pointer == TEMPLATE and self.after_print:
            return value is not _GONE and _template_print(value) == self.after_print
        if pointer == REPLICAS and self.after_replicas is not None:
            return value == self.after_replicas
        return None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Change":
        before, resource = d.get("before"), d.get("resource") or "deployment"
        if resource == "deployment" and isinstance(before, dict) and "template" in before and "object" not in before:
            # recorded by version 0.4.1 or older, or by a teammate who has it
            before = {**before, "object": {
                "apiVersion": "apps/v1", "kind": "Deployment",
                "metadata": {"name": before.get("name") or d.get("name"), "labels": before.get("labels") or {},
                             "annotations": before.get("annotations") or {}},
                "spec": {**(before.get("spec") or {}), "replicas": before.get("replicas"), "template": before["template"]}}}
        return cls(**{k: d.get(k) for k in ("name", "kind", "words", "after_revision")}, before=before,
                   resource=resource, after_print=d.get("after_print") or "",
                   after_replicas=d.get("after_replicas"), after_state=d.get("after_state") or "",
                   after_uid=d.get("after_uid") or "", after_parts=d.get("after_parts") or {})

    @property
    def ref(self) -> str:
        return f"{self.resource}/{self.name}"


# ── every other kind `try` covers ─────────────────────────────────────────────
# Deployments keep their own path above (`rollout undo` keeps their history). These are restored from the exact
# object as it was before the command, kept here and, for the cluster timer, in a ConfigMap the undo Job mounts.
# Secrets are never covered: undoing them would mean storing their values.

OTHER_KINDS = {  # resource -> (api group, version, plural, Kind)
    "statefulset": ("apps", "v1", "statefulsets", "StatefulSet"),
    "daemonset": ("apps", "v1", "daemonsets", "DaemonSet"),
    "configmap": ("", "v1", "configmaps", "ConfigMap"),
    "service": ("", "v1", "services", "Service"),
    "hpa": ("autoscaling", "v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler"),
}
KINDS = {"deployment": ("apps", "v1", "deployments", "Deployment"), **OTHER_KINDS}
WORKLOAD_KINDS = ("deployment", "statefulset", "daemonset")
COVERAGE = ("The undo timer covers Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers (HPA). "
            "Secrets are not undone: that would mean storing their values.")
SKIP_CONFIGMAPS = {"kube-root-ca.crt"}
_VOLATILE_META = ("resourceVersion", "uid", "creationTimestamp", "managedFields", "generation", "selfLink",
                  "deletionTimestamp", "deletionGracePeriodSeconds")


def api_path(resource: str, namespace: str, name: str | None = None) -> str:
    group, version, plural, _ = KINDS[resource]
    base = f"/api/{version}" if not group else f"/apis/{group}/{version}"
    return f"{base}/namespaces/{namespace}/{plural}" + (f"/{name}" if name else "")


def clean_object(resource: str, obj: dict) -> dict:
    """The object as it can be sent back: no status, no server-managed metadata."""
    group, version, _, kind = KINDS[resource]
    o = copy.deepcopy(obj)
    o.pop("status", None)
    o["apiVersion"], o["kind"] = (f"{group}/{version}" if group else version), kind
    meta = o.setdefault("metadata", {})
    for k in _VOLATILE_META:
        meta.pop(k, None)
    return o


def fingerprint(resource: str, obj: dict) -> str:
    """What `try` compares, per kind: what a person changes, not what the server keeps updating."""
    if resource == "configmap":
        part = {"data": obj.get("data") or {}, "binaryData": obj.get("binaryData") or {}}
    else:
        part = copy.deepcopy(obj.get("spec") or {})
        if resource == "service":
            for k in ("clusterIP", "clusterIPs", "ipFamilies", "ipFamilyPolicy", "healthCheckNodePort"):
                part.pop(k, None)
    part["labels"] = (obj.get("metadata") or {}).get("labels") or {}
    return hashlib.sha256(json.dumps(part, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _managed_by_us(obj: dict) -> bool:
    labels = (obj.get("metadata") or {}).get("labels") or {}
    return labels.get("app.kubernetes.io/managed-by") == "sniffdog" or UNDO_LABEL in labels


def snapshot_others(clients: "Clients", namespace: str) -> dict[tuple[str, str], dict]:
    """Every covered object of the namespace except Deployments: (resource, name) -> entry. A kind the account may
    not list is left out (and the change list says what was watched)."""
    from . import kube

    out: dict[tuple[str, str], dict] = {}
    if clients.api is None:
        return out
    for resource in OTHER_KINDS:
        try:
            items = kube.get_json(clients.api, api_path(resource, namespace)).get("items") or []
        except Exception:  # noqa: BLE001 - not allowed, or an API the cluster lacks
            continue
        for obj in items:
            name = (obj.get("metadata") or {}).get("name", "")
            if not name or _managed_by_us(obj) or (resource == "configmap" and name in SKIP_CONFIGMAPS):
                continue
            out[(resource, name)] = {"resource": resource, "name": name,
                                     "uid": (obj.get("metadata") or {}).get("uid", ""),
                                     "print": fingerprint(resource, obj), "object": clean_object(resource, obj),
                                     **({"owned_by": owners} if (owners := _owners_of(obj)) else {})}
    return out


def _notes_apart(old: dict, new: dict) -> list[str]:
    """The labels and annotations that differ, by name; kubectl's own note about its last apply is not one of them."""
    was, now = ({p: v for p, v in parts_of({"metadata": o.get("metadata")}).items() if p != LAST_APPLIED} for o in (old, new))
    return describe_parts(was, now, [p for p in {**was, **now} if was.get(p, _GONE) != now.get(p, _GONE)])


def _same_but_for_kubectls_note(old: dict, new: dict) -> bool:
    def bare(obj: dict) -> dict:
        out = editable(obj)
        out["annotations"].pop(_keys(LAST_APPLIED)[-1], None)
        return out

    return bare(old) == bare(new)


def describe_other(resource: str, old: dict, new: dict) -> list[str]:
    """What changed, in a few words; ConfigMaps by key name, never by value."""
    if resource == "configmap":
        od = {**(old.get("data") or {}), **(old.get("binaryData") or {})}
        nd = {**(new.get("data") or {}), **(new.get("binaryData") or {})}
        words = [f"key {k} added" for k in sorted(set(nd) - set(od))]
        words += [f"key {k} removed" for k in sorted(set(od) - set(nd))]
        words += [f"key {k} changed" for k in sorted(set(od) & set(nd)) if od[k] != nd[k]]
        return words
    os_, ns_ = old.get("spec") or {}, new.get("spec") or {}
    if resource in ("statefulset", "daemonset"):
        words = describe_template(os_.get("template") or {}, ns_.get("template") or {}) \
            if os_.get("template") != ns_.get("template") else []
        if os_.get("replicas") != ns_.get("replicas"):
            words.append(f"replicas {os_.get('replicas')} → {ns_.get('replicas')}")
        if os_.get("updateStrategy") != ns_.get("updateStrategy"):
            words.append("update strategy changed")
        return words or ["spec changed"] * (os_ != ns_)
    if resource == "hpa":
        words = [f"{k} {os_.get(k)} → {ns_.get(k)}" for k in ("minReplicas", "maxReplicas") if os_.get(k) != ns_.get(k)]
        if os_.get("metrics") != ns_.get("metrics"):
            words.append("scaling targets changed")
        if os_.get("behavior") != ns_.get("behavior"):
            words.append("scaling behaviour changed")
        return words or ["spec changed"] * (os_ != ns_)
    words = []
    if os_.get("type") != ns_.get("type"):
        words.append(f"type {os_.get('type')} → {ns_.get('type')}")
    if os_.get("selector") != ns_.get("selector"):
        words.append("selector changed")
    if os_.get("ports") != ns_.get("ports"):
        words.append("ports changed")
    return words or ["spec changed"] * (os_ != ns_)


def diff_others(before: dict, after: dict) -> list[Change]:
    out: list[Change] = []
    for key in sorted(set(before) | set(after)):
        resource, name = key
        b, a = before.get(key), after.get(key)
        if b and not a:
            out.append(Change(name, "deleted", ["deleted"], before=b, resource=resource))
        elif a and not b:
            out.append(Change(name, "created", ["created"], resource=resource, after_print=a["print"],
                              after_state=_state(a["object"]), after_uid=a["uid"]))
        elif b and a and (b["uid"] != a["uid"] or not _same_but_for_kubectls_note(b["object"], a["object"])):
            words = ([] if b["uid"] == a["uid"] else ["deleted and created again"]) + describe_other(
                resource, b["object"], a["object"]) + _notes_apart(b["object"], a["object"])
            if not words:  # an owner or a finalizer: whoever keeps those writes them again
                continue
            out.append(Change(name, "changed", words, before=b, resource=resource, after_print=a["print"],
                              after_state=_state(a["object"]), after_uid=a["uid"]))
    return out


def read_other(clients: "Clients", namespace: str, resource: str, name: str) -> dict | None:
    from . import kube

    try:
        return kube.get_json(clients.api, api_path(resource, namespace, name))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return None
        raise


SIGNED = "sniffdog-undo"  # the name under which the cluster notes what an undo wrote


def _send(clients: "Clients", method: str, path: str, body: dict | list | None = None) -> None:
    from . import kube

    kind = {"content_type": "application/json-patch+json"} if isinstance(body, list) else {}
    status, data = kube.request(clients.api, method, path, body=body, **kind,
                                params=[("fieldManager", SIGNED)] if method != "DELETE" else None)
    if not 200 <= status <= 299 and not (method == "DELETE" and status == 404):
        raise kube.ApiError(status, kube._reason(data), data)


def _create_again(clients: "Clients", namespace: str, resource: str, obj: dict) -> str:
    """Make a deleted object again: a Service with the address and ports it had, or, when somebody has them now, with new ones.
    Returns what to say about that."""
    body = copy.deepcopy(obj)
    body.setdefault("metadata", {})["namespace"] = namespace
    path, spec = api_path(resource, namespace), body.get("spec") or {}
    public = "; its public address may be another one now" if resource == "service" and spec.get("type") == "LoadBalancer" else ""
    try:
        _send(clients, "POST", path, body)
        return public
    except Exception as exc:
        address = spec.get("clusterIP")
        taken = resource == "service" and getattr(exc, "status", None) == 422 and "allocat" in str(exc).lower()
        if not taken:
            raise
    if address != "None":
        spec.pop("clusterIP", None)
        spec.pop("clusterIPs", None)
    spec.pop("healthCheckNodePort", None)
    for port in spec.get("ports") or []:
        port.pop("nodePort", None)
    _send(clients, "POST", path, body)
    return f"; it has another address now (it was {address})" + public


def _hand_back(clients: "Clients", namespace: str, change: "Change") -> None:
    """After a restore: give every field back to the owner it had (server-side apply), if nothing has changed since."""
    before = change.before or {}
    if clients.api is None or not before.get("owned_by"):
        return
    try:
        now = read_other(clients, namespace, change.resource, change.name) or {}
        if parts_of(now) == parts_of(before["object"]):
            _send(clients, "PATCH", api_path(change.resource, namespace, change.name), [
                _test("/metadata/resourceVersion", (now.get("metadata") or {}).get("resourceVersion")),
                {"op": "replace", "path": "/metadata/managedFields", "value": before["owned_by"]}])
    except Exception:  # noqa: BLE001 - it is restored either way; the next apply may ask for --force-conflicts
        return


def undo_other(clients: "Clients", namespace: str, change: Change, attempts: int = 3,
               force: bool = False) -> tuple[bool, str]:
    """Put one non-Deployment object back exactly as it was; safe after the cluster timer already did."""
    ref = change.ref
    for _ in range(attempts):
        try:
            current = read_other(clients, namespace, change.resource, change.name)
            if is_reverted(current, change):
                return True, f"{ref} is already back as it was"
            edited = [] if force else changed_since(current, change)
            if _UNKNOWN in edited:
                return False, f"{ref} was {_UNKNOWN}: it is left as it is (--force restores it)"
            if edited:
                again = change.kind == "deleted" or made_again(current, change)
                how = "was made again since" if again else "was changed again since (somebody edited it)"
                does = "removes" if change.kind == "created" else "overwrites"
                return False, f"{ref} {how}, so it is left as it is: check it by hand (--force {does} it)"
            if change.kind == "created":
                _send(clients, "DELETE", api_path(change.resource, namespace, change.name))
                return True, f"{ref} removed (the command created it)"
            body = copy.deepcopy((change.before or {})["object"])
            body.setdefault("metadata", {})["namespace"] = namespace
            if current is None:
                said = _create_again(clients, namespace, change.resource, body)
                _hand_back(clients, namespace, change)
                return True, f"{ref} is there again, as it was before the command{said}"
            body["metadata"]["resourceVersion"] = (current.get("metadata") or {}).get("resourceVersion")
            if change.resource == "service":  # immutable once set: keep what the cluster has now
                for k in ("clusterIP", "clusterIPs"):
                    if k in (current.get("spec") or {}):
                        body.setdefault("spec", {})[k] = current["spec"][k]
            _send(clients, "PUT", api_path(change.resource, namespace, change.name), body)
            _hand_back(clients, namespace, change)
            freed, waits = free_stuck(clients, namespace, change.name) if change.resource == kinds.STATEFULSET else ([], "")
            return True, f"{ref} restored" + (f"; {', '.join(freed)} was broken and held it up, so it was deleted: it comes back as "
                                              "it was before" if freed else "") + (
                f"; {waits} is still broken, and so is another pod: once the others are ready, delete {waits}, or the StatefulSet "
                "waits for it" if waits else "")
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 409:
                continue
            return False, f"{ref} {NOT_WRITTEN}: {_first_line(exc)}"
    return False, f"{ref} kept changing while it was being restored; check it with kubectl"


def dependents(configmap: str, deployments: list[dict]) -> list[str]:
    """Deployments that read a ConfigMap (env, envFrom, volumes): whose health to watch when it changes."""
    from .sandboxes import referenced

    return sorted(d["metadata"]["name"] for d in deployments if configmap in referenced(d)[0])


def diff(before: dict[str, dict], after: dict[str, dict]) -> list[Change]:
    out: list[Change] = []
    for name in sorted(set(before) | set(after)):
        b, a = before.get(name), after.get(name)
        if b and not a:
            out.append(Change(name, "deleted", ["deleted"], before=b))
        elif a and not b:
            out.append(Change(name, "created", ["created"], after_revision=a["revision"],
                              after_print=_template_print(a["template"]), after_replicas=a["replicas"],
                              after_state=a["state"], after_uid=a["uid"]))
        elif b and a and (b["uid"] != a["uid"] or b["state"] != a["state"]):
            was, now = parts_of(b["object"]), parts_of(a["object"])
            moved = [p for p in sorted({**was, **now}) if was.get(p, _GONE) != now.get(p, _GONE)]
            if not set(moved) - {LAST_APPLIED}:
                continue
            tpl, rep = TEMPLATE in moved, REPLICAS in moved
            words = [] if b["uid"] == a["uid"] else ["deleted and created again"]
            words += describe_template(b["template"], a["template"]) if tpl else []
            if rep:
                words.append(f"replicas {b['replicas']} → {a['replicas']}")
            words += describe_parts(was, now, set(moved) - {TEMPLATE, REPLICAS, LAST_APPLIED})
            out.append(Change(name, "both" if tpl and rep else "template" if tpl else "replicas" if rep else "settings", words,
                              before=b, after_revision=a["revision"], after_print=_template_print(a["template"]),
                              after_replicas=a["replicas"], after_state=a["state"], after_uid=a["uid"],
                              after_parts={p: _print(now.get(p, _GONE)) for p in moved}))
    return out


def _containers(template: dict) -> dict[str, dict]:
    return {c.get("name", ""): c for c in ((template.get("spec") or {}).get("containers") or [])}


def _env_names(c: dict) -> dict[str, str]:
    """env NAME → a fingerprint of its value (never shown; only used to see that it changed)."""
    out = {}
    for e in c.get("env") or []:
        out[e.get("name", "")] = json.dumps({k: v for k, v in e.items() if k != "name"}, sort_keys=True)
    return out


def describe_template(old: dict, new: dict) -> list[str]:
    """What changed between two pod templates, in a few words each, naming env variables but never their values."""
    words: list[str] = []
    oc, nc = _containers(old), _containers(new)
    many = len(set(oc) | set(nc)) > 1
    for name in sorted(set(oc) | set(nc)):
        where = f" ({name})" if many else ""
        o, n = oc.get(name), nc.get(name)
        if o is None:
            words.append(f"container {name} added")
            continue
        if n is None:
            words.append(f"container {name} removed")
            continue
        if o.get("image") != n.get("image"):
            words.append(f"image {_short_image(o.get('image'))} → {_short_image(n.get('image'))}{where}")
        oe, ne = _env_names(o), _env_names(n)
        for k in sorted(set(ne) - set(oe)):
            words.append(f"env {k} added{where}")
        for k in sorted(set(oe) - set(ne)):
            words.append(f"env {k} removed{where}")
        for k in sorted(set(oe) & set(ne)):
            if oe[k] != ne[k]:
                words.append(f"env {k} changed{where}")
        if json.dumps(o.get("envFrom"), sort_keys=True) != json.dumps(n.get("envFrom"), sort_keys=True):
            words.append(f"envFrom changed{where}")
        for part in ("limits", "requests"):
            ol = (o.get("resources") or {}).get(part) or {}
            nl = (n.get("resources") or {}).get(part) or {}
            for res in sorted(set(ol) | set(nl)):
                if ol.get(res) != nl.get(res):
                    words.append(f"{res} {part[:-1]} {ol.get(res) or 'none'} → {nl.get(res) or 'none'}{where}")
        for part in ("command", "args"):
            if o.get(part) != n.get(part):
                words.append(f"{part} changed{where}")
        for part in ("livenessProbe", "readinessProbe", "startupProbe"):
            if o.get(part) != n.get(part):
                words.append(f"{part.replace('Probe', ' probe')} changed{where}")
    om, nm = (old.get("metadata") or {}), (new.get("metadata") or {})
    oa = {k: v for k, v in (om.get("annotations") or {}).items()}
    na = {k: v for k, v in (nm.get("annotations") or {}).items()}
    restart_keys = {"kubectl.kubernetes.io/restartedAt", "sniffdog.ai/restartedAt"}
    if any(oa.get(k) != na.get(k) for k in restart_keys):
        words.append("restarted")
    if not words:
        words.append("pod template changed")
    return words


_KINDS = {"deploy", "deployment", "deployments", "deployment.apps", "deployments.apps"}


def named_deployments(argv: list[str]) -> list[str]:
    """Deployments a command names (`deploy/x`, `deployment x`), to read their metrics before it runs."""
    out = []
    for i, tok in enumerate(argv):
        kind, slash, name = tok.partition("/")
        if slash and kind.lower() in _KINDS and name:
            out.append(name)
        elif tok.lower() in _KINDS and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            out.append(argv[i + 1].split("/")[-1])
    return list(dict.fromkeys(out))


def _short_image(image: str | None) -> str:
    if not image:
        return "none"
    return image.rsplit("/", 1)[-1]


# ── the cluster timer ─────────────────────────────────────────────────────────

def kubectl_image(git_version: str) -> str:
    """The official kubectl image matching the cluster, e.g. registry.k8s.io/kubectl:v1.30.2."""
    if os.getenv("SNIFFDOG_KUBECTL_IMAGE"):
        return os.environ["SNIFFDOG_KUBECTL_IMAGE"]
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", git_version or "")
    tag = f"v{m.group(1)}.{m.group(2)}.{m.group(3)}" if m else "v1.31.0"
    return f"registry.k8s.io/kubectl:{tag}"


def fires_at(deadline: float) -> float:
    """When a timer in the cluster has its turn: the first whole minute after the deadline."""
    return deadline // 60 * 60 + 60


def cron_moment(schedule: str, now: float) -> float | None:
    """When the schedule of a timer comes round nearest to now (UTC): it names a minute of a day, without a year."""
    found = re.match(r"(\d+) (\d+) (\d+) (\d+) \*", schedule or "")
    if not found:
        return None
    minute, hour, day, month = map(int, found.groups())
    year, all_ = _dt.datetime.fromtimestamp(now, _dt.timezone.utc).year, []
    for y in (year - 1, year, year + 1):
        with contextlib.suppress(ValueError):  # the 29th of February
            all_.append(_dt.datetime(y, month, day, hour, minute, tzinfo=_dt.timezone.utc).timestamp())
    return min(all_, key=lambda at: abs(at - now), default=None)


def cron_minute_after(deadline: float) -> str:
    """A cron schedule for that minute (UTC)."""
    at = _dt.datetime.fromtimestamp(fires_at(deadline), _dt.timezone.utc)
    return f"{at.minute} {at.hour} {at.day} {at.month} *"


SNAP_MOUNT = "/sniffdog-snapshot"


def timer_names(change_id: str) -> dict:
    base = f"sniffdog-undo-{change_id.removeprefix('ch_')}"
    return {"base": base, "account": base, "role": base, "binding": base, "snapshot": f"{base}-snapshot",
            "keeper": f"{base}-keeper", "check": f"{base}-check"}


def timer_covers(change: Change) -> bool:
    """Everything `try` records can be put back from inside the cluster too, from its saved object."""
    return True


def _back_in_parts(change: Change, live: dict, pointers: list[str]) -> list[dict]:
    """One JSON patch that puts these parts of an object back: each only if it still is what the command left, all of them or
    none. What anybody changes elsewhere on it stays."""
    before = (change.before or {})["object"]
    tests, sets = [_test("/metadata/uid", change.after_uid)], []
    whole: dict[str, dict] = {}  # a map that is not there at all has to be made whole
    for p in sorted(pointers):
        parent, was, now = "/" + "/".join(p.strip("/").split("/")[:-1]), _at(before, p), _at(live, p)
        if len(_keys(p)) > 1 and not isinstance(_at(live, parent), dict):
            if parent not in whole:
                tests.append(_test(parent, None))
            whole.setdefault(parent, {})[_keys(p)[-1]] = was
            continue
        tests.append(_test(p, None if now is _GONE else now))
        if was is not _GONE:
            sets.append({"op": "add", "path": p, "value": was})
        elif now is not _GONE:
            sets.append({"op": "remove", "path": p})
    sets += [{"op": "add", "path": parent, "value": values} for parent, values in whole.items()]
    return tests + sets


def free_stuck(clients: "Clients", namespace: str, name: str, tries: int = 8, wait: float = 1.5) -> tuple[list[str], str]:
    """A StatefulSet waits for a broken pod before it replaces any, that very pod included: what was put back reaches no pod
    until the broken one is deleted. Delete what stands in the way, one at a time. Returns the names, and the pod that could not
    be deleted because another one is not ready either."""
    gone: list[str] = []
    waits = ""
    for attempt in range(tries):
        if attempt:
            time.sleep(wait)
        try:
            sts = read_other(clients, namespace, kinds.STATEFULSET, name)
            if sts is None or not sts.get("status"):
                break
            if ((sts.get("status") or {}).get("observedGeneration") or 0) < ((sts.get("metadata") or {}).get("generation") or 0):
                continue  # it has not looked yet: a pod deleted now would come back as it was
            pods = _pods_of(clients, namespace, sts)
            stuck = kinds.in_the_way(sts, pods, 0.0)  # it runs what has just been undone
            of_now, version = kinds.REVISION_LABEL[kinds.STATEFULSET], sts["status"].get("updateRevision")
            broken = [p["metadata"] for p in pods if not kinds.is_ready(p)]
            old = [m["name"] for m in broken if not m.get("deletionTimestamp") and (m.get("labels") or {}).get(of_now) != version]
            waits = "" if stuck or not old else old[0]
            if not stuck and any((p.get("metadata") or {}).get("deletionTimestamp") or not kinds.is_ready(p) for p in pods):
                continue  # another one is on its way: never two at once
            if not stuck:
                break
            clients.core.delete_namespaced_pod(stuck[0], namespace)
            gone.append(stuck[0])
        except Exception:  # noqa: BLE001 - it is restored either way; the terminal shows how its rollout goes
            break
    return gone, waits


def _freed_by_timer(clients: "Clients", namespace: str, change: "Change", live: dict) -> dict | None:
    """The pod the timer deletes after it has put a StatefulSet back, if it still runs the change then: its last one, which is
    the first to get a change and the first to be given up again. {"pod", "pods", "selector"}, or None where that can't be told."""
    from . import kube

    before = ((change.before or {}).get("object") or {}).get("spec") or {}
    if change.kind != "changed" or before.get("template") == (live.get("spec") or {}).get("template"):
        return None
    status, count = live.get("status") or {}, (live.get("spec") or {}).get("replicas")
    count = 1 if count is None else int(count)
    revision = status.get("updateRevision")
    if not count or not revision or revision == status.get("currentRevision") or (
            status.get("observedGeneration") or 0) < ((live.get("metadata") or {}).get("generation") or 0):
        return None
    if clients.api is not None and kube.can_i(clients.api, "delete", "pods", "", namespace) is False:
        return None  # a timer that may do more than its maker can't be made
    pods = [f"{change.name}-{kinds.first_ordinal(live) + i}" for i in range(count)]
    return {"pod": pods[-1], "pods": pods,
            "selector": f"{kinds.selector_text(live)},{kinds.REVISION_LABEL[kinds.STATEFULSET]}={revision}"}


def _sets(change: "Change", live: dict) -> list[dict]:
    """The steps of a JSON patch that make ``live`` what it was before the command, and touch nothing that is the same."""
    was, now = parts_of((change.before or {})["object"]), parts_of(live)
    moved = [p for p in {**was, **now} if was.get(p, _GONE) != now.get(p, _GONE)]
    return [op for op in _back_in_parts(change, live, moved) if op["op"] != "test"]


def _test(path: str, value) -> dict:
    return {"op": "test", "path": path, "value": value}  # value None: the server accepts it only while there is none


def _guard(clients: "Clients", namespace: str, change: Change, tries: int = 10, wait: float = 0.3) -> str:
    """Give ``change`` what lets the cluster refuse its restore once somebody has edited the object; "" when it has it,
    else why it can't be had."""
    edited, again = "it was edited right after the command", "it was made again right after the command"
    if change.kind == "deleted":
        return ""  # only ever created again, which fails while somebody else's is there
    if not change.after_uid:
        return "which object the command left is not known"
    if change.resource != "deployment":
        live = read_other(clients, namespace, change.resource, change.name)
        if live is None:
            return "it is gone already"
        if made_again(live, change):
            return again
        if not change.after_state or _state(live) != change.after_state:
            return edited
        meta = live.get("metadata") or {}
        if change.resource == "configmap":
            # it has no status, so the version itself says whether anything at all was touched
            if not meta.get("resourceVersion"):
                return "it has no version to check"
            untouched = [_test("/metadata/uid", change.after_uid), _test("/metadata/resourceVersion", meta["resourceVersion"])]
            if change.kind == "created":
                change.guard_tests = untouched
            else:
                change.back = {"": untouched + _sets(change, live)}
        else:  # their version moves with their status: checked part by part instead
            change.guard_tests = [_test("/metadata/uid", change.after_uid), _test("/spec", live.get("spec"))] + [
                _test(f"/metadata/{part}", meta.get(part))
                for part in ("labels", "annotations", "ownerReferences", "finalizers")]
            for _ in range(tries if change.resource == kinds.STATEFULSET and change.kind == "changed" else 0):
                change.free = _freed_by_timer(clients, namespace, change, live)
                if change.free or not live.get("status") or ((live.get("status") or {}).get("observedGeneration") or 0) >= (meta.get("generation") or 0):
                    break
                time.sleep(wait)  # its controller has not numbered the change yet
                live = read_other(clients, namespace, change.resource, change.name) or live
            if change.kind != "created":
                change.back = {"": change.guard_tests + _sets(change, live)}
        return ""
    live = read_deployment(clients, namespace, change.name)
    if live is None:
        return "it is gone already"
    if made_again(live, change):
        return again
    meta = live.get("metadata") or {}
    if change.kind == "created":
        if not change.after_state or _state(live) != change.after_state:
            return edited
        change.guard_tests = [_test("/metadata/uid", change.after_uid),
                              _test("/metadata/generation", meta.get("generation"))] + [
            _test(f"/metadata/{part}", meta.get(part)) for part in ("labels", "ownerReferences", "finalizers")]
        return ""
    if not all(change.as_left(p, _at(live, p)) for p in change.parts):
        return edited
    alone = [p for p in change.parts if p != REPLICAS]
    # its number of pods goes back for itself: whoever moves that meanwhile (an autoscaler) must not hold up the rest
    change.back = {**({"": _back_in_parts(change, live, alone)} if alone else {}),
                   **({"-replicas": _back_in_parts(change, live, [REPLICAS])} if REPLICAS in change.parts else {})}
    return ""


def prepare_guards(clients: "Clients", namespace: str, changes: list[Change]) -> str:
    """"" when every restore the timer would do can be checked, else why one can't: then no timer is armed, so that
    nothing is ever restored blind."""
    for c in changes:
        if not timer_covers(c):
            continue
        try:
            why = _guard(clients, namespace, c)
        except Exception as exc:  # noqa: BLE001
            why = f"it can't be read to check it ({_first_line(exc)})"
        if why:
            return f"{c.ref}: {why}"
    return ""


def guard_step(change: Change, namespace: str, guard_file: str) -> list[str]:
    """kubectl arguments run before the restore: they fail, and it does not run, once the object has been edited."""
    return ["patch", KINDS[change.resource][2], change.name, "-n", namespace, "--type=json", "--patch-file", f"{SNAP_MOUNT}/{guard_file}"]


def free_steps(namespace: str, selector: str, changed: list[str], pods) -> list[list[str]]:
    """kubectl arguments that delete those of the ``changed`` pods which the ``selector`` still picks out, one after the other,
    the way a StatefulSet replaces them. Each only while all other ``pods`` of the set are ready: never two at once."""
    steps = []
    for pod in changed:
        if others := sorted(set(pods) - {pod}):
            steps.append(["wait", "pods", *others, "-n", namespace, "--for=condition=Ready", "--timeout=300s"])
        steps.append(["delete", "pods", "-n", namespace, "-l", selector, "--field-selector", f"metadata.name={pod}",
                      "--ignore-not-found", "--timeout=300s"])
    return steps


def undo_steps(change: Change, namespace: str, snap_file: str = "") -> list[list[str]]:
    """kubectl arguments that undo one change, in order (the image's entrypoint is kubectl). What was changed goes back in one
    write, checks included: whole, or not at all."""
    plural, path = KINDS[change.resource][2], f"{SNAP_MOUNT}/{snap_file}"
    if change.kind == "created":
        return [["delete", plural, change.name, "-n", namespace, "--ignore-not-found"]]
    if change.kind == "deleted":
        return [["create", "-f", path, _SIGN]]
    return [["patch", plural, change.name, "-n", namespace, "--type=json", "--patch-file", path, _SIGN]]


_SIGN = f"--field-manager={SIGNED}"


def _owners_step(change: Change, live_uid: str) -> list[dict] | None:
    """The patch that gives the fields back to their owners after a restore, if nothing has changed since; None without
    server-side apply."""
    before = change.before or {}
    if not before.get("owned_by") or change.kind == "created":
        return None
    parts = [p for p in (change.parts if change.resource == "deployment" else parts_of(before["object"])) if p != REPLICAS]
    return ([_test("/metadata/uid", live_uid)] if live_uid else []) + [
        _test(p, None if (was := _at(before["object"], p)) is _GONE else was) for p in parts
        if not p.startswith("/metadata/") or _at(before["object"], p) is not _GONE] + [
        {"op": "add", "path": "/metadata/managedFields", "value": before["owned_by"]}]


def undo_jobs(change_id: str, namespace: str, changes: list[Change]) -> tuple[list[tuple[str, Change, list[list[str]]]], dict[str, str]]:
    """([(CronJob name, the change, its kubectl steps)], the files those read). Every restore is one write that lands whole or not
    at all, so a job that is tried again never finds half of its own work."""
    from . import kube

    base = timer_names(change_id)["base"]
    jobs: list[tuple[str, Change, list[list[str]]]] = []
    files: dict[str, str] = {}

    def owners(i: int, c: Change) -> list[list[str]]:
        patch = _owners_step(c, c.after_uid if c.kind != "deleted" else "")
        if patch is None:
            return []
        files[f"{i}-owners.json"] = kube.for_kubectl(patch)
        return [["patch", KINDS[c.resource][2], c.name, "-n", namespace, "--type=json", "--patch-file", f"{SNAP_MOUNT}/{i}-owners.json", _SIGN]]

    for i, c in enumerate(changes):
        if c.kind == "deleted":  # only ever created again: that fails while somebody else's is there
            files[f"{i}.json"] = kube.for_kubectl(c.before["object"])
            jobs.append((f"{base}-{i}", c, undo_steps(c, namespace, f"{i}.json") + owners(i, c)))
        elif c.kind == "created":
            if not getattr(c, "guard_tests", None):
                raise ValueError(f"{c.ref} has no check for later edits")
            files[f"guard-{i}.json"] = kube.for_kubectl(c.guard_tests)
            jobs.append((f"{base}-{i}", c, [guard_step(c, namespace, f"guard-{i}.json"), *undo_steps(c, namespace)]))
        else:
            for tail, patch in c.back.items():
                files[f"{i}{tail}.json"] = kube.for_kubectl(patch)
                jobs.append((f"{base}-{i}{tail}", c, undo_steps(c, namespace, f"{i}{tail}.json") + (owners(i, c) if not tail else [])))
        if free := getattr(c, "free", None):
            # a StatefulSet would wait for its broken pod forever. A job of its own: it begins once the set is as it was, however
            # often it has to try, and a pod that takes long can't keep the set itself from going back
            files[f"free-{i}.json"] = kube.for_kubectl([_test("/metadata/uid", c.after_uid), _test(TEMPLATE, _at(c.before["object"], TEMPLATE))])
            jobs.append((f"{base}-{i}-free", c, [guard_step(c, namespace, f"free-{i}.json"),
                                                 *free_steps(namespace, free["selector"], [free["pod"]], free["pods"])]))
    return jobs, files


def role_rules(cronjobs: list[str], changes: list[Change]) -> list[dict]:
    """Only what the undo commands need, only in this namespace, only on these objects (create cannot be limited
    by name in Kubernetes, so a deleted object's kind is the one rule without names)."""
    rules = []
    for resource in sorted({c.resource for c in changes}):
        group, _, plural, _ = KINDS[resource]
        mine = [c for c in changes if c.resource == resource]
        verbs = {"get", "patch"} | ({"delete"} if any(c.kind == "created" for c in mine) else set())
        rules.append({"apiGroups": [group], "resources": [plural], "resourceNames": sorted({c.name for c in mine}),
                      "verbs": sorted(verbs)})
        if any(c.kind == "deleted" for c in mine):
            rules.append({"apiGroups": [group], "resources": [plural], "verbs": ["create"]})
        if stuck := sorted(c.free["pod"] for c in mine if getattr(c, "free", None)):  # to list can't be limited by name
            rules += [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]},
                      {"apiGroups": [""], "resources": ["pods"], "resourceNames": stuck, "verbs": ["delete"]}]
    rules.append({"apiGroups": ["batch"], "resources": ["cronjobs"], "resourceNames": sorted(cronjobs), "verbs": ["get", "delete"]})
    return rules


def timer_bodies(change_id: str, namespace: str, changes: list[Change], deadline: float, image: str,
                 command: str, place: dict | None = None) -> list[tuple[str, dict]]:
    """(kind, body) for every object of the cluster timer, in the order they must be created. ``place``: what lets its pods in and
    onto a node here (``where_it_runs``)."""
    names = timer_names(change_id)
    labels = {UNDO_LABEL: change_id, **MANAGED}
    note = {"sniffdog.io/purpose": "undo timer: reverts a change unless it is kept; safe to delete",
            "sniffdog.io/command": command[:500]}

    def meta(name: str) -> dict:
        return {"name": name, "namespace": namespace, "labels": dict(labels), "annotations": dict(note)}

    jobs, files = undo_jobs(change_id, namespace, changes)
    group = "rbac.authorization.k8s.io"
    out: list[tuple[str, dict]] = [
        ("ServiceAccount", {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": meta(names["account"])}),
        ("Role", {"apiVersion": f"{group}/v1", "kind": "Role", "metadata": meta(names["role"]),
                  "rules": role_rules([name for name, _, _ in jobs], changes)}),
        ("RoleBinding", {"apiVersion": f"{group}/v1", "kind": "RoleBinding", "metadata": meta(names["binding"]),
                         "roleRef": {"apiGroup": group, "kind": "Role", "name": names["role"]},
                         "subjects": [{"kind": "ServiceAccount", "name": names["account"], "namespace": namespace}]}),
    ]
    if files:  # what goes back and the checks. A pod template may carry a password: a Secret, where this account may make one
        kept = {"apiVersion": "v1", "metadata": meta(names["snapshot"]), "immutable": True}  # what goes back is what was there
        out.append(("Secret", {**kept, "kind": "Secret", "type": "Opaque", "stringData": files}) if (place or {}).get("sealed") else
                   ("ConfigMap", {**kept, "kind": "ConfigMap", "data": files}))
    for name, change, steps in jobs:
        steps = [*steps, ["delete", "cronjob", name, "-n", namespace, "--ignore-not-found", "--wait=false"]]  # it never fires again
        reads = any(SNAP_MOUNT in arg for step in steps for arg in step)
        out.append(("CronJob", timer_job(name, namespace, deadline, image, names["account"], labels,
                                         {**note, "sniffdog.io/target": change.ref}, steps,
                                         snapshot=names["snapshot"] if reads else "", place=place, catch_up=CATCH_UP, tries=3)))
    return out


def _container(name: str, image: str, args: list[str], resources: dict | None = None) -> dict:
    """Fit for the strictest security level (Pod Security "restricted") and for quotas that ask every pod for its limits."""
    return {"name": name, "image": image, "args": args, "resources": copy.deepcopy(resources or RESOURCES),
            "terminationMessagePolicy": "FallbackToLogsOnError",
            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "runAsNonRoot": True,
                                "runAsUser": 65532, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}}


RESOURCES = {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"cpu": "500m", "memory": "128Mi"}}


def timer_job(name: str, namespace: str, deadline: float, image: str, account: str, labels: dict, note: dict,
              steps: list[list[str]], *, snapshot: str = "", suspended: bool = False, place: dict | None = None,
              catch_up: int = 600, tries: int = 2) -> dict:
    """A CronJob that runs these kubectl commands once, just after the deadline: as init containers, so in order and none
    after one that failed. The last one takes the CronJob away."""
    pod_labels = {UNDO_LABEL: labels[UNDO_LABEL]}
    return {
        "apiVersion": "batch/v1", "kind": "CronJob",
        "metadata": {"name": name, "namespace": namespace, "labels": dict(labels), "annotations": dict(note)},
        "spec": {
            **({"suspend": True} if suspended else {}),
            "schedule": cron_minute_after(deadline),
            "timeZone": "Etc/UTC",
            "concurrencyPolicy": "Forbid",
            "startingDeadlineSeconds": catch_up,
            "successfulJobsHistoryLimit": 1,
            "failedJobsHistoryLimit": 1,
            "jobTemplate": {
                "metadata": {"labels": dict(pod_labels)},
                "spec": {
                    "backoffLimit": tries,
                    "ttlSecondsAfterFinished": 3600,
                    "template": {"metadata": pod_meta(pod_labels), "spec": pod_spec(image, account, steps, snapshot, place)},
                },
            },
        },
    }


def pod_meta(labels: dict) -> dict:
    """Without the sidecar of a service mesh: the first steps would have no network yet, and the pod would never end."""
    return {"labels": {**labels, "sidecar.istio.io/inject": "false"},
            "annotations": {"sidecar.istio.io/inject": "false", "linkerd.io/inject": "disabled"}}


def pod_spec(image: str, account: str, steps: list[list[str]], snapshot: str = "", place: dict | None = None) -> dict:
    """A pod that runs these kubectl commands one after the other, none after one that failed."""
    place = place or {}
    *before, last = steps
    init = [_container(f"undo-{i}", image, args, place.get("resources")) for i, args in enumerate(before)]
    if snapshot:
        for c in init:
            c["volumeMounts"] = [{"name": "snapshot", "mountPath": SNAP_MOUNT, "readOnly": True}]
    return {"serviceAccountName": account, "restartPolicy": "Never", "initContainers": init,
            "containers": [_container("disarm", image, last, place.get("resources"))],
            "nodeSelector": {"kubernetes.io/os": "linux"},
            **{k: place[k] for k in ("tolerations", "imagePullSecrets") if place.get(k)},
            **({"volumes": [{"name": "snapshot", **({"secret": {"secretName": snapshot}} if place.get("sealed") else
                                                    {"configMap": {"name": snapshot}})}]} if snapshot else {})}


# ── talking to the cluster ────────────────────────────────────────────────────

@dataclass
class Clients:
    """The Kubernetes clients the undo timer uses (duck-typed; tests pass fakes)."""

    apps: Any
    core: Any
    batch: Any = None
    rbac: Any = None
    version: Callable[[], str] = lambda: ""
    context: str = ""
    api: Any = None  # the ApiClient, for permission checks and Prometheus; None in tests


def may_arm(clients: Clients, namespace: str) -> tuple[bool | None, str]:
    """Can this account make the cluster timer here, and take it away again? (yes/no/unknown, what is missing)."""
    if clients.api is None:
        return None, ""
    from . import rights

    if lacks := rights.missing_for_undo(clients.api, namespace):
        return False, f"in {namespace} your account lacks {rights.words(lacks)}"
    return True, ""


def _registry(image: str) -> str:
    first = image.split("/", 1)[0]
    return first if "/" in image and ("." in first or ":" in first or first == "localhost") else "docker.io"


def where_it_runs(clients: Clients, namespace: str, image: str, templates: list[dict]) -> dict:
    """What the timer's pods need to be let in here and to find a node: what the workloads of the namespace tolerate, their pull
    secrets for a registry of one's own, and sizes within the namespace's limits. ``templates``: their pod templates."""
    from . import kube
    from .checks.nodes import quantity

    specs = [t.get("spec") or {} for t in templates]
    tolerations: list[dict] = []
    for t in (t for spec in specs for t in spec.get("tolerations") or []):
        if t not in tolerations:
            tolerations.append(t)
    out: dict = {"tolerations": tolerations[:20]}
    if (home := _registry(image)) != "registry.k8s.io":
        same = [spec for spec in specs if any(_registry(c.get("image") or "") == home for c in spec.get("containers") or [])]
        names = {p.get("name") for spec in same or specs for p in spec.get("imagePullSecrets") or []}
        out["imagePullSecrets"] = [{"name": n} for n in sorted(filter(None, names))]
    try:
        ranges = kube.get_json(clients.api, f"/api/v1/namespaces/{namespace}/limitranges").get("items") or []
    except Exception:  # noqa: BLE001 - it can't be read: the server says so if the sizes don't fit
        ranges = []
    sizes = copy.deepcopy(RESOURCES)
    for limit in (x for r in ranges for x in (r.get("spec") or {}).get("limits") or [] if x.get("type") in ("Container", "Pod")):
        for what in ("cpu", "memory"):
            low, high = (limit.get("min") or {}).get(what), (limit.get("max") or {}).get(what)
            for part in ("requests", "limits"):
                if low and (quantity(sizes[part][what]) or 0) < (quantity(low) or 0):
                    sizes[part][what] = low
                if high and (quantity(sizes[part][what]) or 0) > (quantity(high) or 0):
                    sizes[part][what] = high
            if (limit.get("maxLimitRequestRatio") or {}).get(what):
                sizes["requests"][what] = sizes["limits"][what]
    if sizes != RESOURCES:
        out["resources"] = sizes
    return {k: v for k, v in out.items() if v}


def in_words(said: str) -> str:
    """What a cluster answers, short enough for a person and without the object it says it about."""
    from .copies import in_short

    return in_short(str(said or "").removeprefix("Error creating: "))


def _answer(exc: BaseException) -> str:
    """What the cluster said when a call failed."""
    from .masking import error_words

    return in_words(error_words(exc)) or _first_line(exc)


def not_let_in(clients: Clients, namespace: str, image: str, place: dict) -> str:
    """Why the namespace would not let a pod of the timer in (its security level, a quota, a rule of the company); "" when it would,
    or when this account can't ask. The server checks it like any other pod and keeps nothing."""
    from . import kube
    from .copies import refused

    if clients.api is None:
        return ""
    pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {
        "generateName": "sniffdog-undo-", "namespace": namespace, "labels": dict(MANAGED),
        # some clusters let no pod in that nobody owns
        "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job", "name": "sniffdog-undo", "controller": True,
                             "uid": "00000000-0000-4000-8000-000000000000"}]},
        "spec": pod_spec(image, "default", [["version", "--client"]], place=place)}
    try:
        status, data = kube.request(clients.api, "POST", f"/api/v1/namespaces/{namespace}/pods", params=[("dryRun", "All")], body=pod)
    except Exception:  # noqa: BLE001 - it can't be asked: the rehearsal shows it
        return ""
    said = "" if 200 <= status <= 299 else refused(kube.api_error(status, kube._reason(data)))
    if "being terminated" in said:
        return f"{namespace} is being deleted"
    return f"the namespace would not let the undo's pod in: {said}" if said else ""


def clock_ahead(clients: Clients) -> float:
    """By how many seconds the cluster's clock is ahead of this machine's; 0 when they hardly differ or it can't be told."""
    return round(in_cluster_time(clients.api, 0.0), 1)


def real_clients(context: str | None = None) -> Clients:
    from kubernetes import client

    from . import kube

    api = kube.api_client(context)

    def version() -> str:
        try:
            return str(kube.get_json(api, "/version").get("gitVersion") or "")
        except Exception:  # noqa: BLE001
            return ""

    return Clients(apps=client.AppsV1Api(api), core=client.CoreV1Api(api), batch=client.BatchV1Api(api),
                   rbac=client.RbacAuthorizationV1Api(api), version=version, context=kube.current_context(context),
                   api=api)


def _d(obj) -> dict:
    from .executors import _api_dict

    return _api_dict(obj)


def list_deployments(clients: Clients, namespace: str) -> list[dict]:
    if clients.api is not None:  # as the server writes them: the client's own models drop what they don't know
        from . import kube

        return kube.get_json(clients.api, api_path("deployment", namespace)).get("items") or []
    return _d(clients.apps.list_namespaced_deployment(namespace)).get("items") or []


def default_namespace(context: str | None = None) -> str:
    try:
        from . import kube

        contexts, active = kube._config().list_kube_config_contexts(config_file=kube._kubeconfig())
        wanted = context or os.getenv("SNIFFDOG_KUBE_CONTEXT")
        chosen = next((c for c in contexts if c.get("name") == wanted), None) if wanted else active
        return ((chosen or {}).get("context") or {}).get("namespace") or "default"
    except Exception:  # noqa: BLE001
        return "default"


def in_cluster_time(api, at: float) -> float:
    """A moment of this machine's clock, by the cluster's. The timer fires by the cluster's: on a laptop some minutes behind (WSL
    after a sleep, say) its minute would already be over there, and it would wait a year for the next one."""
    from . import kube

    before, said, after = time.time(), kube.server_time(api, timeout=4) if api is not None else None, time.time()
    off = said - (before + after) / 2 if said is not None else 0.0
    return at + off if abs(off) > 5 else at


def arm_cluster_timer(clients: Clients, change_id: str, namespace: str, changes: list[Change], deadline: float,
                      command: str, templates: list[dict] | None = None,
                      planned: Callable[[list[str]], None] | None = None) -> tuple[bool, str, list[str]]:
    """(made, why not, names created). ``deadline`` by the cluster's clock. Anything half-made is removed again when a later step
    fails; what could not be is named. That it can really undo something here is only known after its ``rehearsal``.
    ``planned`` hears the names of its CronJobs before the first is made: somebody may have to look for them later."""
    if clients.batch is None or clients.rbac is None:
        return False, "no access to create Jobs and Roles", []
    if why := prepare_guards(clients, namespace, changes):
        return False, why, []
    from . import kube

    image = kubectl_image(clients.version())
    place = where_it_runs(clients, namespace, image, templates or []) if clients.api is not None else {}
    for sealed in (True, False) if clients.api is not None and kube.can_i(clients.api, "create", "secrets", "", namespace) else (False,):
        made = _make(clients, change_id, namespace, changes, deadline, image, command, {**place, "sealed": sealed}, planned)
        if made[0] or not sealed or "secret" not in made[1].lower():
            return made
    return made


def _make(clients: Clients, change_id: str, namespace: str, changes: list[Change], deadline: float, image: str, command: str,
          place: dict, planned: Callable[[list[str]], None] | None) -> tuple[bool, str, list[str]]:
    bodies = timer_bodies(change_id, namespace, changes, deadline, image, command, place)
    if sum(len(text) for kind, b in bodies if kind in ("Secret", "ConfigMap") for text in (b.get("stringData") or b["data"]).values()) > 900_000:
        return False, "what it would have to put back is too big for one object (1 MiB)", []
    names = timer_names(change_id)
    # what only works once the change is back can't be rehearsed: fields that return to their owners, a pod that is waited for
    steps = [[*c["args"], "--dry-run=server"] for kind, b in bodies if kind == "CronJob" and not b["metadata"]["name"].endswith("-free")
             for c in b["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"]
             if not any(a.endswith("-owners.json") for a in c["args"])][:REHEARSED]
    first = next(b for kind, b in bodies if kind == "CronJob")["metadata"]
    steps.append(["delete", "cronjob", first["name"], "-n", namespace, "--dry-run=server"])
    check = check_job(change_id, namespace, steps, image, first["labels"],
                      names["snapshot"] if any(kind in ("Secret", "ConfigMap") for kind, _ in bodies) else "", place)
    if planned is not None:
        planned([b["metadata"]["name"] for kind, b in bodies if kind == "CronJob"])
    return make_timer(clients, change_id, namespace, [*bodies, ("Job", check)], place=place, image=image,
                      lasts=deadline - time.time() + CLEARED_AFTER)


REHEARSED = 40  # steps of the undo that are rehearsed, when there are very many


def check_job(change_id: str, namespace: str, steps: list[list[str]], image: str, labels: dict, snapshot: str = "",
              place: dict | None = None) -> dict:
    """The Job that runs an undo's commands right away, as a dry run: ``rehearsal`` reads from it whether they can run here."""
    names = timer_names(change_id)
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {
        "name": names["check"], "namespace": namespace, "labels": {**labels, PART_LABEL: "check"},
        "annotations": {"sniffdog.io/purpose": "shows that the undo can run here: the same commands, as a dry run; safe to delete"}},
        "spec": {"backoffLimit": 2, "activeDeadlineSeconds": 600, "ttlSecondsAfterFinished": A_WEEK, "template": {
            "metadata": pod_meta({UNDO_LABEL: change_id, PART_LABEL: "check"}),
            "spec": pod_spec(image, names["account"], steps, snapshot, place)}}}


def _keeper(change_id: str, namespace: str, like: dict, image: str, place: dict | None, lasts: float) -> dict:
    """A Job that runs no pods and owns everything of a timer: when its time is up the cluster deletes it, and all of that with it,
    also when nobody on this side ever comes back."""
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {
        "name": timer_names(change_id)["keeper"], "namespace": namespace,
        "labels": {**(like.get("labels") or {}), PART_LABEL: "keeper"},
        "annotations": {"sniffdog.io/purpose": "owns an undo timer and takes it away in the end; it runs no pods"}},
        "spec": {"parallelism": 0, "completions": 1, "backoffLimit": 0, "activeDeadlineSeconds": max(60, int(lasts)),
                 "ttlSecondsAfterFinished": 0, "template": {
                     "spec": pod_spec(image or "registry.k8s.io/pause:3.10", "default", [["version", "--client"]], place=place)}}}


def _owner(kind: str, name: str, uid: str) -> dict:
    return {"apiVersion": "batch/v1", "kind": kind, "name": name, "uid": uid, "controller": False, "blockOwnerDeletion": False}


def make_timer(clients: Clients, change_id: str, namespace: str, bodies: list[tuple[str, dict]], *, owned: bool = False,
               place: dict | None = None, image: str = "", lasts: float = A_WEEK) -> tuple[bool, str, list]:
    """Create a timer's objects in their order: (made, why not, names created).

    Everything belongs to a keeper of its own, and the keeper to the CronJobs: whichever goes first, after an undo or when the time
    is up, the rest goes with it. ``lasts``: seconds after which the cluster clears all of it away, whatever became of everybody.
    With ``owned`` there is no keeper: the first is a CronJob that all the others belong to, so that they go when it goes; then the
    last item is that one, as they refer to it."""
    made: list[tuple[str, str]] = []
    create = {"ServiceAccount": lambda b: clients.core.create_namespaced_service_account(namespace, b),
              "Role": lambda b: clients.rbac.create_namespaced_role(namespace, b),
              "RoleBinding": lambda b: clients.rbac.create_namespaced_role_binding(namespace, b),
              "CronJob": lambda b: clients.batch.create_namespaced_cron_job(namespace, b),
              "Job": lambda b: clients.batch.create_namespaced_job(namespace, b),
              "ConfigMap": lambda b: clients.core.create_namespaced_config_map(namespace, b),
              "Secret": lambda b: clients.core.create_namespaced_secret(namespace, b)}

    def put(kind: str, body: dict) -> str:
        made.append((kind, body["metadata"]["name"]))  # before the answer: that can get lost when the object is there
        done = create[kind](body)
        return str(((_d(done) if done is not None else {}).get("metadata") or {}).get("uid") or "")

    owner: dict = {}
    crons: list[dict] = []
    keeper = _keeper(change_id, namespace, bodies[0][1]["metadata"], image, place, lasts)
    try:
        if not owned:
            try:
                uid = put("Job", keeper)
                owner = _owner("Job", keeper["metadata"]["name"], uid) if uid else {}
            except Exception as exc:  # noqa: BLE001 - it only tidies up: the timer works without it
                if getattr(exc, "status", None) not in (403, 422):
                    raise
        for kind, body in bodies:
            name = body["metadata"]["name"]
            if owner:
                body["metadata"]["ownerReferences"] = [owner]
            uid = put(kind, body)
            if owned and not owner:
                owner = _owner("CronJob", name, uid or _d(clients.batch.read_namespaced_cron_job(name, namespace))["metadata"]["uid"])
            elif kind == "CronJob" and uid:
                crons.append(_owner("CronJob", name, uid))
        if not owned and owner and crons:
            try:
                clients.batch.patch_namespaced_job(keeper["metadata"]["name"], namespace, {"metadata": {"ownerReferences": crons}})
            except Exception:  # noqa: BLE001 - then the keeper stays until its own time is up
                pass
    except BaseException as exc:  # forbidden, an old cluster without CronJob timeZone, or somebody pressed Ctrl-C
        disarm(clients, namespace, change_id, names=made)
        if not isinstance(exc, Exception):
            raise
        stays = [n for k, n in made if k == "CronJob"]
        try:
            stays = list(live_crons(clients, namespace, change_id, stays)) if stays else []
        except Exception:  # noqa: BLE001 - nobody can look: they may be there
            pass
        status = getattr(exc, "status", None)
        said = _answer(exc)
        if "being terminated" in said:
            why = f"{namespace} is being deleted"
        elif status == 422 and "timeZone" in said:
            why = "the cluster does not know time zones in CronJobs (Kubernetes 1.27 or newer is needed)"
        elif status in (403, 422):
            why = f"the cluster did not let the timer in: {said}"
        else:
            why = f"creating the timer failed ({said})"
        return False, why, [f"CronJob/{n}" for n in stays]
    return True, "", [owner] if owned else [f"{k}/{n}" for k, n in made]


# ── does it work here? ────────────────────────────────────────────────────────

CHECKING, PROVEN, UNPROVEN = "checking", "proven", "failed"
TURNED_DOWN = "turned down"  # it ran, and the server refused its write without a reason: as it does when the object is not as it was
NO_REHEARSAL = "its trial run there is gone"
_NO_IMAGE = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable")
_MOVED_ON = ("the object has been modified", "testing path", "test operation", "value failed", "already exists")
_NO_REASON = "rejected our request due to an error in our request"
IMAGE_PATIENCE, NODE_PATIENCE = 45.0, 180.0  # seconds before a missing image or node counts as an answer


def rehearsal(clients: Clients, namespace: str, change_id: str, waited: float) -> tuple[str, str]:
    """(state, why not): whether the undo has shown that it can run in this cluster. The rehearsal runs the very commands of the
    undo there, as a dry run, with the same account, image and pod settings. ``waited``: seconds since it was sent."""
    name = timer_names(change_id)["check"]
    try:
        job = _d(clients.batch.read_namespaced_job(name, namespace))
    except Exception as exc:  # noqa: BLE001
        return (UNPROVEN, NO_REHEARSAL) if getattr(exc, "status", None) == 404 else (CHECKING, "")
    st = job.get("status") or {}
    if st.get("succeeded"):
        return PROVEN, ""
    over = next((c for c in st.get("conditions") or [] if c.get("type") == "Failed" and c.get("status") == "True"), None)
    try:
        pods = _d(clients.core.list_namespaced_pod(namespace, label_selector=f"{UNDO_LABEL}={change_id},{PART_LABEL}=check")).get("items") or []
    except Exception:  # noqa: BLE001
        pods = []
    pods.sort(key=lambda p: str((p.get("metadata") or {}).get("creationTimestamp") or ""))
    for pod in reversed(pods):
        status = pod.get("status") or {}
        placed = next((c for c in status.get("conditions") or [] if c.get("type") == "PodScheduled"), {})
        if placed.get("status") == "False" and waited > NODE_PATIENCE:
            return UNPROVEN, f"no node takes its pod: {in_words(placed.get('message') or '')}"
        for c in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
            waiting, ended = (c.get("state") or {}).get("waiting") or {}, (c.get("state") or {}).get("terminated") or {}
            if waiting.get("reason") in _NO_IMAGE and (waited > IMAGE_PATIENCE or waiting["reason"] == "InvalidImageName"):
                return UNPROVEN, (f"its image {c.get('image')} can't be pulled there ({waiting['reason']}); SNIFFDOG_KUBECTL_IMAGE names "
                                  "another one")
            if waiting.get("reason") in ("CreateContainerConfigError", "CreateContainerError", "RunContainerError"):
                return UNPROVEN, f"its pod can't start: {in_words(waiting.get('message') or waiting['reason'])}"
            if ended.get("exitCode"):
                said = in_words((ended.get("message") or "").strip().splitlines()[-1] if (ended.get("message") or "").strip() else "")
                if any(x in said for x in _MOVED_ON):
                    return PROVEN, ""  # it ran and reached the cluster; that something has been edited since is for the undo itself
                if _NO_REASON in said:
                    return TURNED_DOWN, said
                return (UNPROVEN, f"it failed there: {said or 'exit code ' + str(ended['exitCode'])}") if over else (CHECKING, "")
    if over:
        return UNPROVEN, f"its pod did not get through: {in_words(over.get('message') or over.get('reason') or 'no reason given')}"
    if not pods and waited > 5:
        try:
            events = _d(clients.core.list_namespaced_event(namespace, field_selector=f"involvedObject.name={name}")).get("items") or []
        except Exception:  # noqa: BLE001
            events = []
        if refused := next((e for e in reversed(events) if e.get("reason") == "FailedCreate"), None):
            return UNPROVEN, f"its pod is not let in: {in_words(refused.get('message') or '')}"
        if waited > NODE_PATIENCE:
            return UNPROVEN, "the cluster has not started it (is its controller manager running?)"
    return CHECKING, ""


# ── ending it ─────────────────────────────────────────────────────────────────

@dataclass
class Stopped:
    """What became of a timer that somebody wanted to end."""

    gone: bool = True  # nothing of it will act any more
    begun: str = ""  # "running", "done" or "failed": the cluster had begun to undo before that
    why: str = ""  # why it could not be ended, or only be suspended
    left: list[str] = field(default_factory=list)  # CronJobs that are still there


def live_crons(clients: Clients, namespace: str, change_id: str, names: list[str]) -> dict[str, bool]:
    """{CronJob that is still there: whether it is suspended}. Raises when that can't be seen."""
    try:
        items = _d(clients.batch.list_namespaced_cron_job(namespace, label_selector=f"{UNDO_LABEL}={change_id}")).get("items") or []
    except Exception as exc:
        if getattr(exc, "status", None) != 403 or not names:
            raise
        items = []
        for n in names:  # an account that may read them by name only
            try:
                items.append(_d(clients.batch.read_namespaced_cron_job(n, namespace)))
            except Exception as one:
                if getattr(one, "status", None) != 404:
                    raise
    # read by name they may be anybody's: the names come from a record, and a teammate can have written that
    return {i["metadata"]["name"]: bool((i.get("spec") or {}).get("suspend")) for i in items
            if not i["metadata"].get("deletionTimestamp") and (i["metadata"].get("labels") or {}).get(UNDO_LABEL) == change_id}


def stop_timer(clients: Clients, namespace: str, change_id: str, names: list[str] | None = None) -> Stopped:
    """End the timer of a change, and look whether that worked. An undo that has already begun is never cut off half-way: then
    ``begun`` is "running" and nothing is deleted. ``names``: its CronJobs, as far as they are known."""
    if clients.batch is None:
        return Stopped()
    names = list(names or [])
    try:
        crons = live_crons(clients, namespace, change_id, names)
    except Exception as exc:  # noqa: BLE001
        return Stopped(gone=False, why=_answer(exc), left=names)
    for n in crons:  # from here on none starts
        try:
            clients.batch.patch_namespaced_cron_job(n, namespace, {"spec": {"suspend": True}})
        except Exception:  # noqa: BLE001 - deleting may still work
            pass
    begun = timer_fired(clients, namespace, change_id) or ""
    if begun == "running":
        return Stopped(gone=False, begun=begun, why="the cluster is undoing it right now", left=list(crons))
    why = ""
    for n in crons:
        try:
            clients.batch.delete_namespaced_cron_job(n, namespace, propagation_policy="Background")
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 404:
                why = _answer(exc)
    try:
        left = live_crons(clients, namespace, change_id, names) if crons else {}
    except Exception as exc:  # noqa: BLE001
        return Stopped(gone=False, begun=begun, why=why or _answer(exc), left=list(crons))
    if left:
        return Stopped(gone=all(left.values()), begun=begun, why=why or "it is still there", left=sorted(left))
    if not begun and (begun := timer_fired(clients, namespace, change_id) or "") == "running":
        return Stopped(gone=False, begun=begun, why="the cluster is undoing it right now")
    disarm(clients, namespace, change_id)
    return Stopped(begun=begun)


def _set_time(clients: Clients, namespace: str, cronjob: str, deadline: float) -> None:
    moved = _d(clients.batch.patch_namespaced_cron_job(cronjob, namespace, {"spec": {"schedule": cron_minute_after(deadline)}}))
    for owner in ((moved or {}).get("metadata") or {}).get("ownerReferences") or []:  # its keeper has to outlast it
        if owner.get("kind") != "Job":
            continue
        try:
            keeper = _d(clients.batch.read_namespaced_job(owner["name"], namespace))
            lasts = int(deadline + CLEARED_AFTER - _ts((keeper.get("status") or {}).get("startTime") or keeper["metadata"].get("creationTimestamp")))
            if lasts > ((keeper.get("spec") or {}).get("activeDeadlineSeconds") or 0):
                clients.batch.patch_namespaced_job(owner["name"], namespace, {"spec": {"activeDeadlineSeconds": lasts}})
        except Exception:  # noqa: BLE001 - it has hours to spare
            pass


def reschedule(clients: Clients, namespace: str, cronjobs: list[str], deadline: float) -> bool:
    ok, deadline = True, in_cluster_time(clients.api, deadline)
    for name in cronjobs:
        try:
            _set_time(clients, namespace, name, deadline)
        except Exception:  # noqa: BLE001
            ok = False
    return ok


KEPT_BY, UNDONE_BY = "sniffdog.io/kept-by", "sniffdog.io/undone-by"


def _all_crons(clients: Clients, namespace: str, change_id: str) -> list[dict]:
    return _d(clients.batch.list_namespaced_cron_job(namespace, label_selector=f"{UNDO_LABEL}={change_id}")).get("items") or []


def keep_from_elsewhere(clients: Clients, namespace: str, change_id: str, by: str) -> str:
    """Keep a change whose record is on another computer: all of its timer is switched off and says who wanted that. The computer
    the change was made on reads it there and takes the timer away; when that never comes back, the timer's keeper does in the end.
    Returns why it may still be undone; empty when nothing of the timer will act."""
    off: list[str] = []

    def on_again() -> None:  # a change must not go back in pieces
        for name in off:
            with contextlib.suppress(Exception):
                clients.batch.patch_namespaced_cron_job(name, namespace, {"metadata": {"annotations": {KEPT_BY: None}}, "spec": {"suspend": False}})

    try:
        crons = _all_crons(clients, namespace, change_id)
        if not crons:
            return "its undo timer is not in the cluster"
        for c in crons:
            clients.batch.patch_namespaced_cron_job(c["metadata"]["name"], namespace, {
                "metadata": {"annotations": {KEPT_BY: by[:200]}}, "spec": {"suspend": True}})
            off.append(c["metadata"]["name"])
        if begun := timer_fired(clients, namespace, change_id):
            return "the cluster is undoing it right now" if begun == "running" else "the cluster had already undone it"
        now = _all_crons(clients, namespace, change_id)
        if len(now) < len(crons) or not all((c.get("spec") or {}).get("suspend") for c in now):
            on_again()
            return "it could not be switched off"
        return ""
    except Exception as exc:  # noqa: BLE001
        on_again()
        return _answer(exc)


def undo_from_elsewhere(clients: Clients, namespace: str, change_id: str, by: str, patience: float = 90.0) -> str:
    """Undo a change whose record is on another computer: what its timer would run at its time runs now. Returns what is in the way;
    empty when the cluster has done it."""
    try:
        crons = _all_crons(clients, namespace, change_id)
        if not crons:
            return "its undo timer is not in the cluster"
        for c in crons:
            job = (c.get("spec") or {}).get("jobTemplate") or {}
            clients.batch.create_namespaced_job(namespace, {"apiVersion": "batch/v1", "kind": "Job", "metadata": {
                "name": f"{c['metadata']['name'][:58]}-now", "labels": dict((job.get("metadata") or {}).get("labels") or {UNDO_LABEL: change_id}),
                "annotations": {UNDONE_BY: by[:200]}}, "spec": job["spec"]})
    except Exception as exc:  # noqa: BLE001
        return _answer(exc)
    until = time.monotonic() + patience
    while (state := timer_fired(clients, namespace, change_id)) not in ("done", "failed") and time.monotonic() < until:
        time.sleep(1.0)
    return "" if state == "done" else "the cluster could not do it" if state == "failed" else "the cluster is still at it"


def ended_elsewhere(clients: Clients, namespace: str, change_id: str) -> tuple[str, str]:
    """("kept" | "undone", by whom) when somebody did that from another computer. Only what they wrote on the timer counts: one that
    is merely gone may have been taken away by anybody, and then the undo at the deadline must not be left out."""
    if clients.batch is None:
        return "", ""
    try:
        notes = [((c.get("metadata") or {}).get("annotations") or {}).get(KEPT_BY) if (c.get("spec") or {}).get("suspend") else None
                 for c in _all_crons(clients, namespace, change_id)]
        if notes and all(notes):
            return "kept", notes[0]
        jobs = _d(clients.batch.list_namespaced_job(namespace, label_selector=f"{UNDO_LABEL}={change_id},!{PART_LABEL}")).get("items") or []
        by = [((j.get("metadata") or {}).get("annotations") or {}).get(UNDONE_BY) for j in jobs]
        if any(by) and timer_fired(clients, namespace, change_id) == "done":
            return "undone", next(filter(None, by))
    except Exception:  # noqa: BLE001 - it can't be seen now
        pass
    return "", ""


def move_timer(clients: Clients, namespace: str, change_id: str, cronjobs: list[str], old: float, new: float) -> str:
    """Give the undo in the cluster another time (both by its own clock); "" when all of it has it, else why it keeps the old one.
    All or nothing: a change must not go back in pieces."""
    if not cronjobs:
        return ""
    if timer_fired(clients, namespace, change_id):
        return "the cluster has begun to undo it"
    moved: list[str] = []
    for name in cronjobs:
        try:
            _set_time(clients, namespace, name, new)
            moved.append(name)
        except Exception as exc:  # noqa: BLE001
            for back in moved:
                with contextlib.suppress(Exception):
                    _set_time(clients, namespace, back, old)
            return "it is gone from the cluster" if getattr(exc, "status", None) == 404 else _answer(exc)
    return ""


def disarm(clients: Clients, namespace: str, change_id: str, names: list[tuple[str, str]] | None = None) -> list[str]:
    """Delete the timer objects (all of them, by label, unless given). Idempotent; returns what was removed."""
    removed: list[str] = []
    if clients.batch is None and clients.rbac is None:
        return removed
    selector = f"{UNDO_LABEL}={change_id}"
    deleters = {
        "Job": (lambda: clients.batch.list_namespaced_job(namespace, label_selector=f"{selector},{PART_LABEL}"),
                lambda n: clients.batch.delete_namespaced_job(n, namespace, propagation_policy="Background")),
        "CronJob": (lambda: clients.batch.list_namespaced_cron_job(namespace, label_selector=selector),
                    lambda n: clients.batch.delete_namespaced_cron_job(n, namespace, propagation_policy="Background")),
        "RoleBinding": (lambda: clients.rbac.list_namespaced_role_binding(namespace, label_selector=selector),
                        lambda n: clients.rbac.delete_namespaced_role_binding(n, namespace)),
        "Role": (lambda: clients.rbac.list_namespaced_role(namespace, label_selector=selector),
                 lambda n: clients.rbac.delete_namespaced_role(n, namespace)),
        "ServiceAccount": (lambda: clients.core.list_namespaced_service_account(namespace, label_selector=selector),
                           lambda n: clients.core.delete_namespaced_service_account(n, namespace)),
        "ConfigMap": (lambda: clients.core.list_namespaced_config_map(namespace, label_selector=selector),
                      lambda n: clients.core.delete_namespaced_config_map(n, namespace)),
        # by its name: Secrets are never listed or read
        "Secret": (lambda: {"items": [{"metadata": {"name": timer_names(change_id)["snapshot"]}}]},
                   lambda n: clients.core.delete_namespaced_secret(n, namespace)),
    }
    for kind in ("CronJob", "Job", "RoleBinding", "Role", "ServiceAccount", "ConfigMap", "Secret"):
        lister, deleter = deleters[kind]
        if names is not None:
            targets = [n for k, n in names if k == kind]
        else:
            try:
                targets = [(i.get("metadata") or {}).get("name") for i in (_d(lister()).get("items") or [])]
            except Exception:  # noqa: BLE001
                continue
        for n in targets:
            try:
                deleter(n)
                removed.append(f"{kind}/{n}")
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "status", None) != 404:
                    continue
    return removed


def timer_fired(clients: Clients, namespace: str, change_id: str) -> str | None:
    """'running', 'done', 'failed' or None: what the undo's Jobs do or did, as far as the cluster still knows. As long as one of
    them runs, it is running."""
    try:
        jobs = _d(clients.batch.list_namespaced_job(namespace, label_selector=f"{UNDO_LABEL}={change_id},!{PART_LABEL}")).get("items")
    except Exception:  # noqa: BLE001
        return None
    states = []
    for j in jobs or []:
        st = j.get("status") or {}
        over = {c.get("type") for c in st.get("conditions") or [] if c.get("status") == "True"}
        states.append("done" if st.get("succeeded") or "Complete" in over else "failed" if "Failed" in over else "running")
    if not states:
        return None
    return next(s for s in ("running", "failed", "done") if s in states)


def _first_line(exc: BaseException) -> str:
    text = str(getattr(exc, "reason", "") or exc).strip().splitlines()
    return (text[0] if text else type(exc).__name__)[:160]


NOT_WRITTEN = "could not be restored"  # the cluster was not reached, or did not take it


# ── undoing from the terminal ─────────────────────────────────────────────────

def made_again(current: dict | None, change: Change) -> bool:
    """Whether what has the name now is another object than the one the command left."""
    left = change.after_uid
    if not left and change.kind in ("template", "replicas", "both"):  # recorded before this was kept
        left = (change.before or {}).get("uid")
    return current is not None and bool(left) and (current.get("metadata") or {}).get("uid") != left


def is_reverted(current: dict | None, change: Change) -> bool:
    """Is this object already back the way it was (the cluster timer or a person got there first)?"""
    if change.kind == "created":
        return current is None
    if current is None or made_again(current, change):
        return False
    before = change.before or {}
    if change.resource != "deployment":
        if fingerprint(change.resource, current) != before.get("print"):
            return False
        return change.kind == "deleted" or not _notes_apart(before.get("object") or current, current)
    entry = snapshot_entry(current)
    if change.kind == "deleted":  # something by that name exists again: is it what was there before?
        return entry["template"] == before.get("template") and entry["replicas"] == before.get("replicas")
    if not change.after_parts:  # recorded by an older version, which knew these two
        return (entry["template"] == before.get("template") or not change.template_changed) and (
            entry["replicas"] == before.get("replicas") or not change.replicas_changed)
    return all(_at(current, p) == _at(before["object"], p) for p in change.parts if p != LAST_APPLIED)


_UNKNOWN = "recorded by an older version, so later edits can't be checked"


def changed_since(current: dict | None, change: Change) -> list[str]:
    """What has been edited since the command left it, which an undo would throw away. Empty when nothing has."""
    if current is None:
        return []
    if change.resource != "deployment":
        if change.kind == "deleted" or made_again(current, change):
            return ["it was made again"]
        if not change.after_state:
            return [_UNKNOWN]
        return [] if _state(current) == change.after_state else ["it"]
    entry, before = snapshot_entry(current), change.before or {}
    if made_again(current, change) or (not change.after_uid and before.get("uid") and entry["uid"] != before["uid"]):
        return ["the object"]  # made again under the same name
    if change.kind == "created":
        if not change.after_state:
            return [_UNKNOWN]
        return [] if entry["state"] == change.after_state else ["it"]
    out = [_part_name(p) for p in _edited_parts(current, change)]
    return [_UNKNOWN] if _UNKNOWN in out else out


def _edited_parts(current: dict, change: Change) -> list[str]:
    """The parts of a Deployment the command changed that somebody has changed again since. An undo writes those the command
    changed and no others, so other edits of the Deployment stay whatever happens."""
    out = []
    for p in change.parts:
        now, was = _at(current, p), _at(change.before["object"], p)
        same = now == was or p == TEMPLATE and _GONE not in (now, was) and _template_print(now) == _template_print(was)
        left = change.as_left(p, now)
        if left is None and not same:
            return ["/x/" + _UNKNOWN]
        if not left and not same and p != LAST_APPLIED:
            out.append(p)
    return out


def not_back(current: dict | None, change: Change) -> tuple[list[str], list[str]]:
    """(the parts of a Deployment that are not as before the command, those that are again), by name."""
    if current is None or change.resource != "deployment" or not change.after_parts:
        return [], []
    parts = [p for p in change.parts if p != LAST_APPLIED]
    still = [p for p in parts if _at(current, p) != _at(change.before["object"], p)]
    return [_part_name(p) for p in still], [_part_name(p) for p in parts if p not in still]


def edited_since(current: dict | None, change: Change) -> bool:
    """Whether anything a person could have edited differs from what was there right after the command."""
    return current is not None and bool(change.after_state) and _state(current) != change.after_state


def read_deployment(clients: Clients, namespace: str, name: str) -> dict | None:
    if clients.api is not None:
        return read_other(clients, namespace, "deployment", name)
    try:
        return _d(clients.apps.read_namespaced_deployment(name, namespace))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return None
        raise


def undo_change(clients: Clients, namespace: str, change: Change, attempts: int = 3,
                force: bool = False) -> tuple[bool, str]:
    """Restore one object as it was; (ok, what happened). Safe to run after the cluster timer already did it. What
    somebody changed again since the command is left alone unless ``force``."""
    if change.resource != "deployment":
        return undo_other(clients, namespace, change, attempts, force)
    for _ in range(attempts):
        try:
            current = read_deployment(clients, namespace, change.name)
            if is_reverted(current, change):
                return True, f"{change.name} is already back as it was"
            edited = [] if force else changed_since(current, change)
            if _UNKNOWN in edited:
                return False, f"{change.name} was {_UNKNOWN}: it is left as it is (--force restores it)"
            if change.kind == "deleted" and current is not None:
                return False, (f"{change.name} was made again since, so it is left as it is: check it by hand")
            if "the object" in edited:
                does = "removes" if change.kind == "created" else "overwrites"
                return False, (f"{change.name} was made again since, so it is left as it is: check it by hand "
                               f"(--force {does} it)")
            skip = _edited_parts(current, change) if edited and change.kind != "created" else []
            parts = [p for p in change.parts if p not in skip] if change.kind not in ("created", "deleted") else []
            said = " and ".join(edited)
            if edited and not set(parts) - {LAST_APPLIED}:
                return False, f"{change.name}: {said} changed again since, so it is left as it is: check it by hand"
            if change.kind == "created":
                _delete_deployment(clients, namespace, change.name)
                return True, f"{change.name} removed (the command created it)"
            before = change.before or {}
            if change.kind == "deleted":
                if clients.api is not None:
                    _create_again(clients, namespace, "deployment", before["object"])
                    _hand_back(clients, namespace, change)
                else:
                    clients.apps.create_namespaced_deployment(namespace, copy.deepcopy(before["object"]))
                return True, f"{change.name} is there again, as it was before the command"
            if current is None:
                return False, f"{change.name} is gone: somebody deleted it since. It is left as it is"
            body = copy.deepcopy(current)
            for p in parts:
                _put_at(body, p, _at(before["object"], p))
            # replace with the resourceVersion just read: if anything changed it in between, read again
            if clients.api is not None:
                _send(clients, "PUT", api_path("deployment", namespace, change.name), body)
            else:
                clients.apps.replace_namespaced_deployment(change.name, namespace, body)
            _hand_back(clients, namespace, change)
            names = [f"{before['replicas']} replicas" if p == REPLICAS else _part_name(p) for p in parts if p != LAST_APPLIED]
            restored = f"{change.name} restored ({_listed(names)})"
            if edited:
                return False, f"{restored}; {said} changed again since and was left as it is: check it by hand"
            return True, restored
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 409:
                continue
            return False, f"{change.name} {NOT_WRITTEN}: {_first_line(exc)}"
    return False, f"{change.name} kept changing while it was being restored; check it with kubectl"


def _delete_deployment(clients: Clients, namespace: str, name: str) -> None:
    if clients.api is not None:
        _send(clients, "DELETE", api_path("deployment", namespace, name))
    else:
        clients.apps.delete_namespaced_deployment(name, namespace, propagation_policy="Background")


def _listed(names: list[str], most: int = 4) -> str:
    """"a", "a and b", "a, b, c, d and 3 more"."""
    if len(names) > most:
        names = [*names[:most], f"{len(names) - most} more"]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}" if names else "nothing"


# ── health ────────────────────────────────────────────────────────────────────

@dataclass
class Health:
    """One reading of how the changed workloads are doing."""

    at: float
    rollout: dict = field(default_factory=dict)  # name -> {desired, updated, ready, available, unavailable, done}
    waiting: dict = field(default_factory=dict)  # reason -> number of new pods in it
    waiting_message: str = ""
    restarts: int = 0  # since the change
    oom_kills: int = 0  # on new pods, since the change
    metrics: dict = field(default_factory=dict)  # deployment -> metric -> value now
    progress_deadline: bool = False


def _rollout(dep: dict) -> dict:
    spec, st = dep.get("spec") or {}, dep.get("status") or {}
    desired = spec.get("replicas") if spec.get("replicas") is not None else 1
    meta = dep.get("metadata") or {}
    observed = (st.get("observedGeneration") or 0) >= (meta.get("generation") or 0)
    updated, ready = st.get("updatedReplicas") or 0, st.get("readyReplicas") or 0
    available, unavailable = st.get("availableReplicas") or 0, st.get("unavailableReplicas") or 0
    done = observed and updated >= desired and available >= desired and (st.get("replicas") or 0) <= desired
    return {"desired": desired, "updated": updated, "ready": ready, "available": available,
            "unavailable": unavailable, "done": done}


def _rollout_other(resource: str, obj: dict) -> dict:
    """The same summary as _rollout for a StatefulSet or DaemonSet."""
    st, meta = obj.get("status") or {}, obj.get("metadata") or {}
    observed = (st.get("observedGeneration") or 0) >= (meta.get("generation") or 0)
    if resource == "daemonset":
        desired = st.get("desiredNumberScheduled") or 0
        updated, ready = st.get("updatedNumberScheduled") or 0, st.get("numberReady") or 0
        available = st.get("numberAvailable") or 0
    else:
        desired = (obj.get("spec") or {}).get("replicas") or 0
        updated, ready = st.get("updatedReplicas") or 0, st.get("readyReplicas") or 0
        available = st.get("availableReplicas", ready) or 0
    done = observed and updated >= desired and available >= desired
    return {"desired": desired, "updated": updated, "ready": ready, "available": available,
            "unavailable": max(0, desired - available), "done": done}


def _pods_of(clients: Clients, namespace: str, dep: dict) -> list[dict]:
    labels = ((dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    if not labels:
        return []
    selector = ",".join(f"{k}={v}" for k, v in labels.items())
    return _d(clients.core.list_namespaced_pod(namespace, label_selector=selector)).get("items") or []


def _ts(text: str | None) -> float:
    if not text:
        return 0.0
    try:
        return _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class Watcher:
    """Reads the changed Deployments' health; restarts and OOM kills count only from the moment of the change."""

    def __init__(self, clients: Clients, namespace: str, changes: list[Change], started: float,
                 metric_read: Callable[[str, str], float | None] | None = None,
                 also: list[str] | None = None) -> None:
        """``also``: Deployments to watch although they did not change (they read a ConfigMap that did)."""
        self.clients, self.namespace, self.changes, self.started = clients, namespace, changes, started
        self.metric_read = metric_read
        self.watch = [(c.resource, c.name) for c in changes
                      if c.resource in WORKLOAD_KINDS and c.kind != "deleted"]
        self.watch += [("deployment", n) for n in also or [] if ("deployment", n) not in self.watch]
        self._base: dict[str, int] = {}  # pod/container -> restarts not caused by the change

    def baseline(self, names: list[str]) -> dict[str, dict]:
        """Metric levels of these Deployments just before the change: name -> metric -> value."""
        out: dict[str, dict] = {}
        for name in names:
            for m in WATCHED_METRICS:
                v = self._metric(name, m)
                if v is not None:
                    out.setdefault(name, {})[m] = v
        return out

    def _metric(self, name: str, metric: str) -> float | None:
        if self.metric_read is None:
            return None
        from .prometheus import k8s_entity_id

        try:
            return self.metric_read(k8s_entity_id(self.namespace, name), metric)
        except Exception:  # noqa: BLE001
            return None

    def read(self, now: float) -> Health:
        h = Health(at=now)
        counts: dict[str, int] = {}
        for resource, name in self.watch:
            dep = (read_deployment(self.clients, self.namespace, name) if resource == "deployment"
                   else read_other(self.clients, self.namespace, resource, name))
            if dep is None:
                continue
            h.rollout[name] = _rollout(dep) if resource == "deployment" else _rollout_other(resource, dep)
            for cond in (dep.get("status") or {}).get("conditions") or []:
                if cond.get("type") == "Progressing" and cond.get("reason") == "ProgressDeadlineExceeded":
                    h.progress_deadline = True
            for pod in _pods_of(self.clients, self.namespace, dep):
                pname = (pod.get("metadata") or {}).get("name", "")
                created = _ts((pod.get("metadata") or {}).get("creationTimestamp"))
                new_pod = created >= self.started - 5
                for st in (pod.get("status") or {}).get("containerStatuses") or []:
                    key = f"{pname}/{st.get('name')}"
                    counts[key] = st.get("restartCount") or 0
                    # a pod made by the change counts from zero; an older pod from when watching began
                    self._base.setdefault(key, 0 if new_pod else counts[key])
                    waiting = (st.get("state") or {}).get("waiting") or {}
                    if new_pod and waiting.get("reason") in STUCK:
                        h.waiting[waiting["reason"]] = h.waiting.get(waiting["reason"], 0) + 1
                        h.waiting_message = h.waiting_message or (waiting.get("message") or "")[:160]
                    last = (st.get("lastState") or {}).get("terminated") or {}
                    if last.get("reason") == "OOMKilled" and _ts(last.get("finishedAt")) >= self.started:
                        h.oom_kills += 1
            for m in WATCHED_METRICS if resource == "deployment" else ():  # the metric names match Deployment pods
                v = self._metric(name, m)
                if v is not None:
                    h.metrics.setdefault(name, {})[m] = v
        h.restarts = sum(max(0, v - self._base.get(k, 0)) for k, v in counts.items())
        return h


class Rules:
    """When to undo on its own. Never on one noisy reading: each rule needs evidence that persists."""

    def __init__(self, before: dict[str, dict], *, stuck_seconds: float = STUCK_SECONDS,
                 readings: int = WORSE_READINGS) -> None:
        self.before = {k: dict(v) for k, v in (before or {}).items()}  # deployment -> metric -> level before
        self.stuck_seconds, self.readings = stuck_seconds, readings
        self._stuck_since: float | None = None
        self._worse: dict[tuple[str, str], int] = {}

    def worse(self, name: str, metric: str, now_value: float | None) -> bool:
        b = (self.before.get(name) or {}).get(metric)
        if b is None or now_value is None:
            return False
        return now_value > b * (1 + WORSE_RATIO) and now_value - b >= WORSE_FLOOR.get(metric, 0.0)

    def check(self, h: Health) -> str | None:
        """A one-sentence reason to undo now, or None."""
        if h.oom_kills:
            return ("a new pod was OOMKilled after the change"
                    if h.oom_kills == 1 else f"new pods were OOMKilled {h.oom_kills} times after the change")
        if h.waiting:
            self._stuck_since = self._stuck_since if self._stuck_since is not None else h.at
            if h.at - self._stuck_since >= self.stuck_seconds:
                reason = max(h.waiting, key=h.waiting.get)
                n = h.waiting[reason]
                msg = f": {h.waiting_message}" if h.waiting_message else ""
                return (f"{'a new pod has' if n == 1 else f'{n} new pods have'} been in {reason} for "
                        f"{human_duration(h.at - self._stuck_since)}{msg}")
        else:
            self._stuck_since = None
        if h.progress_deadline:
            return "the rollout passed its progress deadline without finishing"
        for name in sorted(set(self.before) | set(h.metrics)):
            for m in WATCHED_METRICS:
                v = (h.metrics.get(name) or {}).get(m)
                if v is None:
                    continue  # a missing reading neither counts against the change nor resets the count
                if self.worse(name, m, v):
                    self._worse[(name, m)] = self._worse.get((name, m), 0) + 1
                    if self._worse[(name, m)] >= self.readings:
                        b = self.before[name][m]
                        return (f"{metric_label(m)} of {name} rose from {fmt_metric(m, b)} to {fmt_metric(m, v)} "
                                f"and stayed there for {self.readings} readings in a row")
                else:
                    self._worse[(name, m)] = 0
        return None


def metric_label(metric: str) -> str:
    return {"error_rate": "error rate", "p99_latency": "p99 latency"}.get(metric, metric.replace("_", " "))


def fmt_metric(metric: str, v: float | None) -> str:
    if v is None:
        return "-"
    if metric == "error_rate":
        return f"{v:.2g}%" if v < 10 else f"{v:.0f}%"
    if metric == "p99_latency":
        return f"{v:.0f} ms"
    return f"{v:.3g}"


# ── the record of each change: on this machine, and on the team server when logged in ──
# On a team, every save also goes to the server, so a teammate sees the change on its timer and can keep or undo
# it from their own terminal. A change made on another machine is fetched from the server when it is asked for.


REMOTE_EVERY = 10.0
_HERE_ONLY = ("terminal",)  # what a record says about this machine: nobody else needs it
# What a change was. For one that was made here this machine's own words count, whatever a server answers: an undo writes that
# into the cluster
_WHAT_IT_WAS = ("changes", "namespace", "context", "cluster", "command")
_remote: dict[str, tuple[float, dict | None]] = {}


def _team():
    try:
        from sniffdog import addons

        return addons.sync()
    except Exception:  # noqa: BLE001 - used without the CLI
        return None

def store_dir() -> Path:
    from sniffdog import backends

    return Path(backends.HOME) / "changes"


def _path(change_id: str) -> Path:
    if not re.fullmatch(r"ch_[a-z0-9]{4,12}", change_id or ""):
        raise ValueError(f"'{change_id}' is not a change id (they look like ch_ab3k9z)")
    return store_dir() / f"{change_id}.json"


def _keep_local_snapshots(record: dict, path: Path) -> dict:
    """A copy from the team server can still carry sealed snapshots (no key here, or an older copy): never let it
    replace the snapshots this machine already has in the clear, or a later undo here would be impossible."""
    changes = record.get("changes") or []
    if _readable(record):
        return record
    try:
        here = {c.get("name"): c.get("before") for c in json.loads(path.read_text(encoding="utf-8")).get("changes") or []}
    except (OSError, ValueError):
        return record
    kept = []
    for c in changes:
        before = c.get("before")
        if isinstance(before, dict) and set(before) == {"sealed"} and here.get(c.get("name")) is not None:
            c = {**c, "before": here[c.get("name")]}
        kept.append(c)
    return {**record, "changes": kept}


def save(record: dict, *, share: bool = True) -> None:
    record = {k: v for k, v in record.items() if k != "locked"}  # how this machine sees it, not part of the record
    if not record.get("by"):
        try:
            from sniffdog.addons import me

            record["by"] = me()
        except Exception:  # noqa: BLE001
            pass
    path = _path(record["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    record = _keep_local_snapshots(record, path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=1, default=str), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # the snapshot is enough to see how the workload is configured
    except OSError:
        pass
    os.replace(tmp, path)
    team = _team() if share else None
    if team is not None and record.get("namespace"):  # sealed and queued; the server keeps its own author and updated_by
        team.push_change({k: v for k, v in record.items() if k not in _HERE_ONLY})


def load(change_id: str, *, fresh: bool = False) -> dict | None:
    """This machine's record of a change; on a team, the server's when it is newer or only there. ``fresh``: ask the server now,
    however lately it was asked."""
    try:
        path = _path(change_id)
    except ValueError:
        return None
    try:
        here = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        here = None
    team = _team()
    there = None
    if team is not None:  # `try` polls its own record every second: ask the server at most every few seconds
        hit = _remote.get(change_id)
        if hit and not fresh and time.time() - hit[0] < REMOTE_EVERY:
            there = hit[1]
        else:
            there = team.pull_change(change_id)
            _remote[change_id] = (time.time(), there)
    return _newer(here, there)


def _newer(here: dict | None, there: dict | None) -> dict | None:
    """Two copies of one change. The server's is the team's truth (it says who kept or undid it), except when this
    machine finished the change and the server has not heard yet: a finished change never goes back to armed."""
    if here is None or there is None:
        return here or there
    if here.get("status") != ARMED and there.get("status") == ARMED:
        return here
    if here.get("status") == ARMED and there.get("status") != ARMED:
        save(dict(there), share=False)  # a teammate kept or undid it: this machine's copy catches up
    return {**there, **{k: here[k] for k in (*_HERE_ONLY, *(_WHAT_IT_WAS if _readable(here) else ())) if k in here}}


def _readable(record: dict) -> bool:
    """Whether the snapshots in it are in the clear: a copy of a teammate's change can be here without."""
    return not any(isinstance(c.get("before"), dict) and set(c["before"]) == {"sealed"} for c in record.get("changes") or [])


def update(change_id: str, **fields) -> dict | None:
    record = load(change_id)
    if record is None:
        return None
    record.update(fields)
    save(record)
    return record


def all_records(limit: int = 50) -> list[dict]:
    """Recent changes, newest first: this machine's, and on a team everyone's (those this person may see)."""
    d = store_dir()
    mine: dict[str, dict] = {}
    if d.is_dir():
        for p in d.glob("ch_*.json"):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
                mine[r["id"]] = r
            except (OSError, ValueError, KeyError):
                continue
    team = _team()
    for r in (team.pull_changes(max(limit, 50)) or []) if team is not None else []:
        if r.get("id"):
            mine[r["id"]] = _newer(mine.get(r["id"]), r)
    out = sorted(mine.values(), key=lambda r: r.get("created") or 0, reverse=True)
    return out[:limit]


def latest_armed(by: str | None = None) -> dict | None:
    """The newest change still on a timer; with ``by``, only one that person made (so a bare `keep` never picks a
    teammate's change)."""
    return next((r for r in all_records(500) if r.get("status") == ARMED and (by is None or r.get("by") in (by, None))),
                None)


def finish(record: dict, status: str, reason: str = "", now: float | None = None) -> dict:
    record.update(status=status, reason=reason, finished=now or time.time())
    save(record)
    return record
