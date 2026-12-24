"""What agents type, and what they hear when it does not fit.

An agent that hears "error" can only guess; one that hears a sentence with the right names in it goes on by itself. So the
spellings agents use are accepted (``deploy/web``, ``shop/web``, a number where a setting is text), an input a tool does not
have is said instead of ignored, and a workload that is not there comes back with the ones that are.
"""

from __future__ import annotations

import json
import re
import time

LONGEST = 1500  # letters of an error: an input that is repeated in it may be very long
SHOWN = 12  # names listed when a name was not found
_KIND = re.compile(r"(?i)^(?:deployments?|deploy)(?:\.apps)?/")
_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
OTHER_KINDS = {"statefulset": "StatefulSet", "daemonset": "DaemonSet"}
_OTHER = re.compile(r"(?i)^(?:(statefulset|sts)|(?:daemonset|ds))s?(?:\.apps)?/")
UNIT_LESS = re.compile(r"\d+(\.\d+)?")


def _workload(namespace: str, name: str) -> tuple[str, str]:
    """(namespace, name) from what an agent wrote for them: ``deploy/web``, or ``shop/web`` in one."""
    namespace, name = namespace.strip(), _KIND.sub("", name.strip())
    if other := _OTHER.match(name):  # another kind stays named: it is not a Deployment of that name
        return namespace, ("statefulset/" if other[1] else "daemonset/") + name[other.end():]
    space, _, rest = name.rpartition("/")
    return (space, rest) if _NAME.fullmatch(space) and namespace in ("", space) else (namespace, name)


def _settings(change):
    """A container change as submit_fix takes it: a list, with environment variables as names and texts."""
    items = [change] if isinstance(change, dict) else change
    if not isinstance(items, list):
        return change
    out = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("env"), list) and all(
                isinstance(e, dict) and set(e) == {"name", "value"} for e in item["env"]):  # as Kubernetes writes it
            item = {**item, "env": {e["name"]: e["value"] for e in item["env"]}}
        if isinstance(item, dict) and isinstance(item.get("env"), dict):
            item = {**item, "env": {k: (str(v).lower() if isinstance(v, bool) else str(v)) if isinstance(v, (bool, int, float)) else v
                                    for k, v in item["env"].items()}}
        out.append(item)
    return out


def target(workload: dict) -> tuple[str, str]:
    """(namespace, name) of what a submission is for, with the kind in the name when it is no Deployment."""
    kind = _OTHER.match(f"{str(workload.get('kind') or '').strip()}/")
    name = str(workload.get("deployment") or workload.get("name") or "")
    return str(workload.get("namespace") or ""), (("statefulset/" if kind[1] else "daemonset/") if kind and "/" not in name else "") + name


ALSO = {"deployment": ("workload", "name", "deploy"), "workload": ("deployment", "name"), "namespace": ("ns",),
        "submission_id": ("id", "submission", "fix", "fix_id"), "test": ("submission_id", "id")}


def tidy(tool: str, arguments: dict, schema: dict | None = None) -> dict:
    """The same inputs in the one spelling the tools take."""
    out = {k: v.strip() if isinstance(v, str) and len(v) < 300 else v for k, v in arguments.items()}
    takes = (schema or {}).get("properties") or {}
    for key, others in ALSO.items():  # what other tools, or other programs, call the same input
        for other in others:
            if key in takes and key not in out and other in out and other not in takes:
                out[key] = out.pop(other)
    if tool == "submit_fix":
        w = out.get("workload")
        if isinstance(w, str):
            w = {"deployment": w}
        if isinstance(w, dict) and re.fullmatch(r"(?i)(deploy(ment)?s?(\.apps)?)?", str(w.get("kind") or "").strip()):
            w = {("deployment" if k == "name" and "deployment" not in w else k): v for k, v in w.items() if k != "kind"}
            if isinstance(w.get("deployment"), str) and isinstance(w.get("namespace", ""), str):
                space, name = _workload(w.get("namespace", ""), w["deployment"])
                w = {**w, "deployment": name, **({"namespace": space} if space else {})}
            out["workload"] = w
        if "change" in out:
            out["change"] = _settings(out["change"])
        if isinstance(out.get("incident"), str):
            out["incident"] = {"summary": out["incident"]}
        return out
    kind = re.fullmatch(r"(?i)(deploy(?:ment)?|statefulset|daemonset)s?(?:\.apps)?", str(out.get("kind") or "").strip())
    if kind and "kind" not in takes and (key := next((k for k in ("deployment", "workload") if isinstance(out.get(k), str) and k in takes), "")):
        del out["kind"]  # {"kind": "StatefulSet", "deployment": "db"}, as kubectl writes it
        if (said := kind[1].lower()) in ("statefulset", "daemonset") and "/" not in out[key]:
            out[key] = f"{said}/{out[key]}"
    for key in ("deployment", "workload"):
        if isinstance(out.get(key), str) and isinstance(out.get("namespace", ""), str):
            space, out[key] = _workload(out.get("namespace", ""), out[key])
            if space:
                out["namespace"] = space
    if isinstance(out.get("submission_id"), str):
        out["submission_id"] = _submission(out["submission_id"].strip("`'\""))
    return out


def _submission(sid: str) -> str:
    """The submission behind a fix's other id (fc_...), which lists and receipts show."""
    if not re.fullmatch(r"fc_[0-9a-f]{6,40}", sid):
        return sid
    from . import guard_context as C

    rows = C.known(lambda: C._rows(C._memory_path(), "SELECT id FROM referee_submissions WHERE contract_id = ?", (sid,)))
    return rows[0]["id"] if rows else sid


# ── what does not fit ─────────────────────────────────────────────────────────

def _listed(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _takes(schema: dict) -> str:
    needed = set(schema.get("required") or [])
    names = [f"{n} (needed)" if n in needed else n for n in schema.get("properties") or {}]
    return f"It takes: {', '.join(names)}." if names else "It takes no inputs."


def misfit(tool: str, error, schema: dict) -> str:
    """Why these inputs were not accepted, from the schema check's own list."""
    missing, wrong = [], []
    for e in error.errors():
        where = ".".join(str(x) for x in e["loc"])
        if e["type"] == "missing":
            missing.append(where)
        else:
            about = str(((schema.get("properties") or {}).get(where) or {}).get("description") or "")
            wrong.append(f"{where}: {str(e['msg']).removeprefix('Value error, ')}" + (f" ({about[:220]})" if about else ""))
    parts = ([f"it needs {_listed(missing)}"] if missing else []) + wrong[:6]
    return f"{tool} did not run: {'; '.join(parts)}. {_takes(schema)}"


def unread(tool: str, arguments: dict, schema: dict) -> str:
    """Inputs the tool does not have: it ran without them, and whoever sent them should know."""
    extra = [k for k in arguments if k not in (schema.get("properties") or {})]
    if not extra:
        return ""
    return f"Note: {tool} has no input {_listed([f'`{k[:40]}`' for k in extra[:5]])}, so that was not used. {_takes(schema)}"


def plain(description: str | None) -> str | None:
    """A tool's description without the spaces that line it up in the source."""
    return re.sub(r"[ \t]*\n[ \t]*", "\n", description).strip() if description else description


def untitled(schema: dict) -> dict:
    """The same schema without the titles pydantic makes from the names of the inputs."""
    inputs = {k: {p: q for p, q in v.items() if p != "title"} if isinstance(v, dict) else v for k, v in (schema.get("properties") or {}).items()}
    return {**{k: v for k, v in schema.items() if k != "title"}, "properties": inputs}


TIMES = {"at", "born", "created_at", "deadline", "expires", "finished", "first", "last", "since", "started", "until", "updated_at", "when"}


def _next(step: str) -> str:
    """A suggested command, for an agent: a tune is started by a person, and what a person would ask Sniffdog's own model is the
    agent's to find out."""
    if step.startswith("sniffdog tune "):
        return f"check_workload, then submit_fix with one value. To compare several at once, the person can run `{step}`."
    if step.startswith("sniffdog ask "):
        return "find the cause: check_workload, dead_pod, and the logs of the container before it restarted"
    return step


def brief(value, key: str = ""):
    """An answer as an agent needs it: nothing that says nothing, times as people write them, numbers without false precision."""
    if isinstance(value, dict):
        return {k: brief(v, k) for k, v in value.items() if v is not None and v != ""}
    if isinstance(value, list):
        return [brief(v, key) for v in value]
    if isinstance(value, str) and key in ("next_step", "command", "what_should_happen_now"):
        return _next(value)
    if isinstance(value, float):
        if key in TIMES and 1.0e9 < value < 4.0e9:
            return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(value))
        return float(f"{value:.4g}") if abs(value) < 10_000 else round(value)
    return value


def laid_out(value) -> str:
    """An answer as JSON with a line for each of its parts: indented all the way down, a third of it would be spaces."""
    if not isinstance(value, dict) or not value:
        return json.dumps(value, ensure_ascii=False)
    rows = []
    for key, part in value.items():
        several = isinstance(part, list) and len(part) > 1 and isinstance(part[0], (dict, list))
        text = "[\n  " + ",\n  ".join(json.dumps(p, ensure_ascii=False) for p in part) + "\n ]" if several else json.dumps(part, ensure_ascii=False)
        rows.append(f" {json.dumps(key, ensure_ascii=False)}: {text}")
    return "{\n" + ",\n".join(rows) + "\n}"


def crash(exc: BaseException) -> str:
    """A failure nobody foresaw, said so that the agent can go on and the person can do something about it."""
    from backend.harness import kube
    from backend.harness.redaction import redact_text

    if kube.is_connection_problem(exc) or getattr(exc, "status", None):
        problem, fix = kube.explain(exc, context=kube.current_context())
        return f"{problem} {fix}"
    from .unexpected import on_this_machine

    if here := on_this_machine(exc):
        return f"{here} It is nothing in your inputs: tell the person."
    what = redact_text(" ".join(f"{type(exc).__name__}: {exc}".split())[:300])[0]
    return (f"Sniffdog itself failed here ({what}). It is nothing in your inputs. Try once more; if it stays, tell the person: "
            "`sniffdog doctor` checks the installation, and the details are in this server's log.")


# ── what is there instead ─────────────────────────────────────────────────────

def _names(api, path: str) -> list[str] | None:
    """The names in one list of the cluster; None when it can't be read."""
    from backend.harness import kube

    try:
        items = kube.get_json(api, path, 4.0, [("limit", "500")]).get("items") or []
        return sorted(str((i.get("metadata") or {}).get("name")) for i in items)
    except Exception:  # noqa: BLE001 - no right to list them, or no answer: then nothing is offered
        return None


def _near(name: str, names: list[str]) -> str:
    """Some of these names, the likeliest first."""
    import difflib

    first = [n for n in names if name and (name.startswith(f"{n}-") or n in name or name in n)]
    first += [n for n in difflib.get_close_matches(name, names, 5, 0.6) if n not in first]
    some = [*first, *(n for n in names if n not in first)][:SHOWN]
    return ", ".join(some) + (f" and {len(names) - SHOWN} more" if len(names) > SHOWN else "")


def no_namespace(api, namespace: str) -> str:
    """Why nothing was found there, when there is no such namespace; "" when there is one, or when it can't be told."""
    names = _names(api, "/api/v1/namespaces") if namespace else None
    return "" if not names or namespace in names else (
        f"There is no namespace {namespace[:80]!r} in this cluster. It has: {_near(namespace, names)}.")


def another_kind(namespace: str, kind: str, name: str) -> str:
    """What a tool says that reads the history of a Deployment, which the other kinds do not have."""
    return (f"{name} in {namespace} is a {OTHER_KINDS[kind]}, and this tool reads only Deployments. check_workload looks at it, and "
            "submit_fix tries a change on some of its own pods first, once the person allows it.")


def nearby(namespace: str, name: str, any_kind: bool = False) -> str:
    """Why there is no such workload, with the names that are there. ``any_kind`` is for a tool that takes a StatefulSet or a
    DaemonSet too; then "" says that it is one, or that it can't be told."""
    from backend.harness import kube

    kind, _, plain = name.rpartition("/")
    kind, plain = (kind, plain) if kind in OTHER_KINDS else ("", name)
    if not plain or not namespace:
        return f"The {'Deployment' if namespace else 'namespace'} is missing: give both, such as shop and checkout."
    if not _NAME.fullmatch(plain) or not _NAME.fullmatch(namespace):
        bad = namespace if _NAME.fullmatch(plain) else plain
        return f"{bad[:80]!r} is no Kubernetes name. Give the namespace and the Deployment's name, such as shop and checkout."
    if kind and not any_kind:
        return another_kind(namespace, kind, plain)
    api = kube.api_client(timeout=4.0)
    if gone := no_namespace(api, namespace):
        return gone
    there = {k: _names(api, f"/apis/apps/v1/namespaces/{namespace}/{k}s") for k in ("deployment", *OTHER_KINDS)}
    for k in [kind] if kind else OTHER_KINDS:
        if plain in (there[k] or []):
            return "" if any_kind else another_kind(namespace, k, plain)
    if kind and there[kind] is None:
        return ""
    none = f"There is no {OTHER_KINDS.get(kind, 'Deployment')} {plain!r} in {namespace}"
    if there["deployment"] is None:
        return f"{none}: check the name and the namespace."
    have = there["deployment"] + ([f"{k}/{n}" for k in OTHER_KINDS for n in there[k] or []] if any_kind else [])
    return f"{none}. " + (f"It has: {_near(plain, have)}." if have else "It has none at all.")
