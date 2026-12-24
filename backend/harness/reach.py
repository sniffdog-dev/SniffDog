"""What a kubectl command will touch, asked before it runs, and what became of that afterwards.

For most commands that change something kubectl can say it itself: the same command, sent as a server-side dry run, answers with
the objects as they would be. For `delete`, `edit`, `rollout restart` and the like the same selection is read instead. Where
neither is possible (a script, a plugin, `exec`) nothing is claimed: then the usual kinds of the namespace are compared.

The command itself only ever runs once, and never here. Secrets are never read."""

from __future__ import annotations

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import kube
from .undo import KINDS, PART_LABEL, SKIP_CONFIGMAPS, UNDO_LABEL, _GONE, _managed_by_us, _print, editable

ASK_SECONDS = 30
MOST = 300  # objects that are looked at one by one

_GLOBAL_VALUES = frozenset(
    "--as --as-group --as-uid --cache-dir --certificate-authority --client-certificate --client-key --cluster --context "
    "--kubeconfig --kuberc --log-flush-frequency -n --namespace --password --profile --profile-output --request-timeout -s --server "
    "--tls-server-name --token --user --username -v --v --vmodule".split())
_VERB_VALUES = frozenset(  # of the commands whose selection is read
    "--field-selector -f --filename --grace-period -k --kustomize -o --output --raw -l --selector --timeout --field-manager "
    "--subresource --chunk-size --pod-selector --skip-wait-for-delete-timeout --replicas --current-replicas".split())
_SELECTS = frozenset("--field-selector -f --filename -k --kustomize -l --selector -R --recursive -A --all-namespaces".split())
_READS = frozenset(
    "get describe logs top explain api-resources api-versions version diff wait events cluster-info config completion options help "
    "kustomize proxy port-forward".split())
_DRY = frozenset("apply create patch label annotate scale replace expose autoscale run set taint".split())
_SELECTION = frozenset("delete edit cordon uncordon drain".split())
COVERED = {(f"{group}/{version}" if group else version, kind) for group, version, _, kind in KINDS.values()} | {
    ("autoscaling/v1", "HorizontalPodAutoscaler")}
# kinds that people change too and that the undo does not know: compared when a command can't say what it touches. Not Secrets:
# to see whether one has changed it would have to be read
USUAL = (("v1", "ServiceAccount"), ("v1", "PersistentVolumeClaim"), ("v1", "ResourceQuota"), ("v1", "LimitRange"), ("batch/v1", "CronJob"),
         ("networking.k8s.io/v1", "Ingress"), ("networking.k8s.io/v1", "NetworkPolicy"), ("policy/v1", "PodDisruptionBudget"),
         ("rbac.authorization.k8s.io/v1", "Role"), ("rbac.authorization.k8s.io/v1", "RoleBinding"))


@dataclass
class Touched:
    """An object that a command is about to touch."""

    version: str
    kind: str
    name: str
    namespace: str = ""  # "" for what belongs to no namespace
    changes: bool | None = None  # whether it would change; None: that is not known
    before: str | None = None  # a fingerprint of how it was; "" when it was not there, None when it can't be told
    pods: int | None = None  # how many it would run then, where the command says it

    @property
    def ref(self) -> str:
        return f"{self.kind.lower()}/{self.name}" if self.name else f"{self.kind.lower()}s"

    @property
    def covered(self) -> bool:
        return (self.version, self.kind) in COVERED and not (self.kind == "ConfigMap" and self.name in SKIP_CONFIGMAPS)


@dataclass
class Reach:
    known: bool = False  # whether kubectl could say it
    objects: list[Touched] = field(default_factory=list)
    reads: bool = False  # the command changes nothing in a cluster
    more: bool = False  # it may delete things that it does not name
    deletes: bool = False  # what it names is deleted, if only to be made again
    orphans: bool = False  # what belongs to that stays

    def namespaces(self) -> list[str]:
        """Where it would change something that can be put back."""
        return sorted({t.namespace for t in self.objects if t.covered and t.changes is not False})

    def uncovered(self) -> list[Touched]:
        return [t for t in self.objects if not t.covered and t.changes is not False]


def program(argv: list[str]) -> str:
    return re.split(r"[\\/]", argv[0])[-1].lower().removesuffix(".exe") if argv else ""


def reads_stdin(argv: list[str]) -> bool:
    """Whether kubectl takes its objects from what is piped in: then that has to be read once, for the question and the command."""
    if program(argv) != "kubectl":
        return False
    own = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    return any(a in ("-f-", "-f=-", "--filename=-") or a == "-" and own[i - 1] in ("-f", "--filename") for i, a in enumerate(own) if i or a != "-")


@dataclass
class _Parsed:
    verb: str = ""
    words: list[str] = field(default_factory=list)  # what follows the verb and is no flag
    common: list[str] = field(default_factory=list)  # flags every kubectl command knows, as they were given
    flags: list[tuple[str, str | None]] = field(default_factory=list)


def _parse(argv: list[str]) -> _Parsed:
    out, i = _Parsed(), 1
    while i < len(argv):
        tok, i = argv[i], i + 1
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            if out.verb:
                out.words.append(tok)
            else:
                out.verb = tok
            continue
        name, eq, value = tok.partition("=")
        if not eq and len(tok) > 2 and tok[1] != "-" and tok[:2] in ("-n", "-s", "-l", "-f", "-k", "-o", "-v"):
            name, eq, value = tok[:2], "=", tok[2:]
        takes = name in _GLOBAL_VALUES or bool(out.verb) and name in _VERB_VALUES
        if takes and not eq and i < len(argv):
            value, i = argv[i], i + 1
            eq = "="
        if name in _GLOBAL_VALUES:
            out.common += [name, value]
        else:
            out.flags.append((name, value if eq else None))
    return out


def _without(argv: list[str], *names: str) -> list[str]:
    """The command without these flags; -o and --output with their values, others only with a value after "="."""
    out, i, end = [], 0, argv.index("--") if "--" in argv else len(argv)
    while i < end:
        tok = argv[i]
        i += 1
        if tok in ("-o", "--output"):
            i += 1
            continue
        if tok.startswith(("--output=", "-o=")) or re.match(r"-o[a-z]", tok) or tok.partition("=")[0] in names:
            continue
        out.append(tok)
    return out + argv[end:]


def _with(argv: list[str], *more: str) -> list[str]:
    at = argv.index("--") if "--" in argv else len(argv)
    return [*argv[:at], *more, *argv[at:]]


def question(argv: list[str]) -> tuple[str, list[list[str]], list[Touched]]:
    """How to learn what the command touches: ("reads" | "dry" | "read" | "", the commands to ask, in order, what is known at once)."""
    p = _parse(argv)
    names = [n for n, _ in p.flags]
    dry = next((v for n, v in p.flags if n == "--dry-run"), "none")
    if p.verb in _READS or not p.verb or dry not in ("none", None, "false") or {"--local", "--list", "-h", "--help"} & set(names):
        return "reads", [], []
    if dry is None:  # `--dry-run` without a value is a dry run too
        return "reads", [], []
    if (p.verb, *p.words[:1]) in (("auth", "can-i"), ("auth", "whoami"), ("rollout", "status"), ("rollout", "history"),
                                  ("apply", "view-last-applied")):
        return "reads", [], []
    first = p.words[0] if p.words else ""
    if p.verb == "apply" and first.endswith("-last-applied"):
        return "", [], []
    if p.verb in _DRY and not (p.verb == "replace" and "--force" in names) or (p.verb, first) == ("rollout", "undo"):
        ask = [_with(_without(argv, "--force", "--dry-run"), "--dry-run=server", "-o", "json"),
               # when the server can't answer that: at least what the files or the names say
               _with(_without(argv, "--force", "--dry-run", "--server-side", "--force-conflicts"), "--dry-run=client", "-o", "json")]
        return "dry", ask, []
    if p.verb in _SELECTION or p.verb == "replace" or p.verb == "rollout" and first in ("restart", "pause", "resume"):
        words = p.words[1:] if p.verb == "rollout" else ["nodes", *p.words] if p.verb in ("cordon", "uncordon", "drain") else p.words
        files = [x for n, v in p.flags if n in ("-f", "--filename", "-k", "--kustomize", "-R", "--recursive") for x in ([n, v] if v else [n])]
        if files:  # what the files name, without asking the cluster for it
            return "read", [[argv[0], "create", *p.common, *files, "--dry-run=client", "--validate=false", "-o", "json"]], []
        known, words = _secrets(words, next((p.common[i + 1] for i, c in enumerate(p.common) if c in ("-n", "--namespace")), ""))
        if not words:
            return "read", [], known
        chosen = [x for n, v in p.flags if n in _SELECTS for x in ([n, v] if v else [n])]
        return "read", [[argv[0], "get", *words, *p.common, *chosen, "--ignore-not-found", "-o", "json"]], known
    return "", [], []


def _secrets(words: list[str], namespace: str) -> tuple[list[Touched], list[str]]:
    """What of ``delete TYPE NAME`` is a Secret, and the words without it: a Secret is not read just to name it."""
    def is_secret(kind: str) -> bool:
        return kind.lower().split(".")[0] in ("secret", "secrets")

    if words and "/" in words[0]:
        mine = [w for w in words if is_secret(w.split("/", 1)[0])]
        return [Touched("v1", "Secret", w.split("/", 1)[1], namespace, True) for w in mine], [w for w in words if w not in mine]
    kinds_ = words[0].split(",") if words else []
    if not any(map(is_secret, kinds_)):
        return [], words
    rest = [k for k in kinds_ if not is_secret(k)]
    return [Touched("v1", "Secret", n, namespace, True) for n in words[1:] or [""]], [",".join(rest), *words[1:]] if rest else []


def documents(text: str) -> list[dict]:
    """The objects kubectl printed: one after the other, or in a List."""
    out, at, reader = [], 0, json.JSONDecoder()
    while (start := text.find("{", at)) >= 0:
        try:
            doc, at = reader.raw_decode(text, start)
        except ValueError:
            break
        out += doc.get("items") or [] if str(doc.get("kind") or "").endswith("List") else [doc]
    return [d for d in out if isinstance(d, dict) and d.get("kind") and (d.get("metadata") or {}).get("name")]


def foresee(argv: list[str], env: dict, clients, namespace: str, stdin: bytes | None = None, run=subprocess.run) -> Reach:
    """What the command will touch. ``namespace``: where it works unless its objects say otherwise."""
    if program(argv) != "kubectl":
        return Reach()
    how, asks, found = question(argv)
    if how == "reads":
        return Reach(known=True, reads=True)
    if not how:
        return Reach()
    said: list[dict] | None = None if asks else []
    by_server = False
    for i, ask in enumerate(asks):
        try:
            done = run(ask, env=env, timeout=ASK_SECONDS, capture_output=True, **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}))
        except (OSError, subprocess.SubprocessError):
            break
        if done.returncode == 0:
            said, by_server = documents(done.stdout.decode("utf-8", "replace")), how == "dry" and i == 0
            break
    if said is None:
        return Reach(objects=found)
    parsed = _parse(argv)
    surely = True if how == "read" or parsed.verb == "scale" else None  # scale answers with the object as it is
    objects = found + [Touched(str(d.get("apiVersion") or "v1"), str(d["kind"]), d["metadata"]["name"], d["metadata"].get("namespace") or "",
                               surely) for d in said]
    after = {id(t): _print(editable(d)) for t, d in zip(objects[len(found):], said)} if by_server else {}
    _look(clients, objects, namespace)
    for t in objects:
        if t.changes is None and id(t) in after and t.before is not None:
            t.changes = t.before != after[id(t)]
    flags = dict(parsed.flags)
    for t, d in zip(objects[len(found):], said):
        n = flags.get("--replicas") if parsed.verb == "scale" else (d.get("spec") or {}).get("replicas") if how == "dry" else None
        t.pods = int(n) if str(n).isdigit() else None
    return Reach(known=True, objects=objects, more="--prune" in flags, deletes=parsed.verb == "delete" or parsed.verb == "replace" and "--force" in flags,
                 orphans=flags.get("--cascade") in ("orphan", "false"))


# ── how things are ────────────────────────────────────────────────────────────

def _plurals(clients, version: str) -> dict[str, tuple[str, bool]]:
    """{kind: (its name in a path, whether it lives in a namespace)} of one API version."""
    try:
        listed = kube.get_json(clients.api, f"/api/{version}" if "/" not in version else f"/apis/{version}")
    except Exception:  # noqa: BLE001
        return {}
    return {r["kind"]: (r["name"], bool(r.get("namespaced"))) for r in listed.get("resources") or [] if "/" not in r["name"]}


def _path(version: str, plural: str, namespace: str, name: str = "") -> str:
    base = f"/api/{version}" if "/" not in version else f"/apis/{version}"
    return base + (f"/namespaces/{namespace}" if namespace else "") + f"/{plural}" + (f"/{name}" if name else "")


def _state_now(clients, t: Touched, plural: str) -> str | None:
    try:
        return _print(editable(kube.get_json(clients.api, _path(t.version, plural, t.namespace, t.name))))
    except Exception as exc:  # noqa: BLE001
        return "" if getattr(exc, "status", None) == 404 else None


def _states(clients, objects: list[Touched], namespace: str) -> list[str | None]:
    versions = sorted({t.version for t in objects})
    with ThreadPoolExecutor(8) as pool:
        kinds = dict(zip(versions, pool.map(lambda v: _plurals(clients, v), versions)))

        def one(t: Touched) -> str | None:
            plural, spaced = kinds[t.version].get(t.kind, ("", True))
            t.namespace = (t.namespace or namespace) if spaced else ""
            return _state_now(clients, t, plural) if plural and t.name and t.kind != "Secret" else None

        return list(pool.map(one, objects[:MOST])) + [None] * len(objects[MOST:])


def _look(clients, objects: list[Touched], namespace: str) -> None:
    for t, state in zip(objects, _states(clients, objects, namespace)):
        t.before = state


def became(clients, reach: Reach, namespace: str) -> list[str]:
    """What the command did to things that can't be put back, a few words each."""
    mine = reach.uncovered()
    out = []
    for t, now in zip(mine, _states(clients, mine, namespace)):
        if t.kind == "Secret":
            out.append(f"{t.ref} (Secrets are not looked at)")
        elif now is None or t.before is None:
            out.append(f"{t.ref} (it can't be read)")
        elif now != t.before:
            out.append(f"{t.ref} {'created' if not t.before else 'deleted' if not now else 'changed'}")
    return out


# ── when a command can't say what it touches ──────────────────────────────────

def survey(clients, namespace: str) -> dict[str, str]:
    """{object: fingerprint} of the usual kinds that the undo does not cover, as far as this account may read them."""
    versions = sorted({v for v, _ in USUAL})
    with ThreadPoolExecutor(8) as pool:
        kinds = dict(zip(versions, pool.map(lambda v: _plurals(clients, v), versions)))

        def listed(what: tuple[str, str]) -> dict[str, str]:
            plural = kinds[what[0]].get(what[1], ("", True))[0]
            try:
                items = kube.get_json(clients.api, _path(what[0], plural, namespace)).get("items") or [] if plural else []
            except Exception:  # noqa: BLE001 - this account may not read them
                return {}
            return {f"{what[1].lower()}/{o['metadata']['name']}": _print(editable(o)) for o in items
                    if not _managed_by_us(o) and not {UNDO_LABEL, PART_LABEL} & set(o["metadata"].get("labels") or {})}

        return {k: v for one in pool.map(listed, USUAL) for k, v in one.items()}


def moved(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return [f"{ref} {'created' if ref not in before else 'deleted' if ref not in after else 'changed'}"
            for ref in sorted({**before, **after}) if before.get(ref, _GONE) != after.get(ref, _GONE)]
