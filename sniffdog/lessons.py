"""What earlier fixes taught, in one sentence each: what was changed, for what trouble, how the test went, and whether it held.

Read from this machine's fix memory, whoever proposed the fix (a person, Sniffdog or another AI agent), with the standard
library only. A lesson about the same workload comes before one about another workload with the same trouble; what failed
comes before what worked, because it is what would be tried again; and old ones fade.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace

from . import guard_context as C
from . import names, terms

HALF_LIFE_DAYS = 90
DAY = 86400.0
# result -> how much there is to learn from it
WEIGHT = {"did not hold": 1.3, "held": 1.2, "made things worse": 1.2, "not proven": 1.0, "declined": 1.0, "proven": 1.0, "weak proof": 0.6,
          "improved": 0.6}
FAILED = ("did not hold", "made things worse", "not proven", "declined")
LEFT_OPEN = "the question was left without an answer"  # ctrl-c or a closed window at an approval: a no to nothing

_cache: dict[str, tuple] = {}  # path -> (what the file looked like, its lessons)


@dataclass(frozen=True)
class Lesson:
    id: str
    namespace: str
    deployment: str
    change: str
    result: str
    text: str
    at: float
    symptoms: frozenset
    parts: frozenset  # the single settings it changed, with their values
    cluster: str = ""  # "": kept before clusters were noted


def _parts(actions: list[dict]) -> frozenset:
    """Every setting a change sets, with its value, so that two changes can be compared."""
    out = set()
    for a in actions:
        patch = a.get("container_patch") or {}
        name = patch.get("container") or ""
        out |= {(name, "image", str(patch["image"]))} if patch.get("image") else set()
        out |= {(name, f"env {k}", str(v)) for k, v in (patch.get("env") or {}).items()}
        out |= {(name, f"{section} {k}", str(v)) for section, values in (patch.get("resources") or {}).items()
                for k, v in (values or {}).items()}
        if not patch and a.get("kind") and a["kind"] != "notify":
            out.add(("", a["kind"], C.change_words({"actions": [a]})))
    return frozenset(out)


def _ago(seconds: float) -> str:
    if seconds < 2 * 3600:
        return f"{max(1, seconds / 60):.0f} min"
    return f"{seconds / 3600:.1f} h" if seconds < 2 * DAY else f"{seconds / DAY:.0f} days"


def _lesson(row: dict, sub: dict | None) -> Lesson | None:
    if row["evidence"] == "simulated" or str(row["id"]).endswith("-p"):  # -p: a proven fix on its way to production
        return None
    contract, detail = C._json(row["contract"], {}), C._json(row["detail"], {})
    actions = [a for a in contract.get("actions") or [] if a.get("kind") != "notify"]
    if not actions:
        return None
    shipped = (sub or {}).get("promotion") == "applied"
    came_back = detail.get("came_back") or {}
    held = detail.get("held") if isinstance(detail.get("held"), dict) else {}  # a text there says why a run was put off
    status, tail = row["outcome"], ""
    reached = sub is None or sub.get("promotion") in ("applied", "applied_as_test")  # only what reached production can come back
    if row["recurred_count"] and reached:
        result = "did not hold"
        after = came_back.get("after_s")
        tail = f"looked good and {'shipped' if shipped else 'was applied'}, but the trouble came back" + (
            f" {_ago(after)} later" if after else "") + ": it did not hold"
    elif status == "confirmed" and held:
        result = "held"
        tail = f"shipped and held in production ({str(held.get('sentence') or '').removeprefix('held: ')})"
    elif status == "confirmed":
        words = C.outcome_words(status, contract, (detail.get("resolved") or {}).get("resolved"), row["evidence"])
        result = {"weak proof": "weak proof", "resolved": "proven", "proven": "proven"}.get(words, "improved")
        tail = {"proven": "proven", "weak proof": "weak proof only (it can fail at the next peak)"}.get(result, words)
        if shipped:
            tail += ", shipped, and no return seen since"
        elif (sub or {}).get("promotion") == "rolled_back":
            result, tail = "not proven", "helped in a test, but was put back after it shipped"
    elif status == "refuted":
        result = tail = "not proven"
    elif status == "aborted":
        result = tail = "made things worse"
    elif status == "rejected":
        result, why = "declined", str(detail.get("detail") or "").split(": ", 1)[-1][:140]
        if why == LEFT_OPEN or why.startswith(C.WITHDRAWN):  # nobody said no: a chat was closed, or an agent took it back for a better one
            return None
        tail = "declined by a person" + (f": {why}" if why else "")
    else:
        return None  # it could not tell: nothing to learn
    metric = ((contract.get("expectations") or [{}])[0] or {}).get("metric") or ""
    trouble = terms.symptoms(f"{contract.get('hypothesis') or ''} {contract.get('failure_type') or ''}")
    if metric in terms.METRICS:
        trouble.add(terms.METRICS[metric])
    change, at = C.change_words(contract), row["finished_at"] or row["proposed_at"]
    of = ", ".join(terms.WORDS[k] for k in sorted(trouble))
    ns, dep = actions[0].get("namespace") or "", actions[0].get("target") or ""
    return Lesson((sub or {}).get("id") or row["id"], ns, dep, change, result,
                  f"{names.where(ns, dep)}: {change}{f' (for {of})' if of else ''}: {tail}", at, frozenset(trouble), _parts(actions),
                  str(detail.get("cluster") or ""))


def everything() -> list[Lesson]:
    """All lessons on this machine, newest first; read again only when the records changed."""
    path = C._memory_path()
    look = C._rows(path, "SELECT count(*) AS n, max(finished_at) AS last, sum(recurred_count) AS back, "
                         "sum(instr(detail, '\"held\": {') > 0) AS held, (SELECT count(promotion) "
                         "FROM referee_submissions) AS sent FROM attempts") or C._rows(
        path, "SELECT count(*) AS n, max(finished_at) AS last, sum(recurred_count) AS back FROM attempts")
    if not look or not look[0]["n"]:
        return []
    state = tuple(look[0].values())
    if path in _cache and _cache[path][0] == state:
        return _cache[path][1]
    subs = {s["contract_id"]: s for s in C._rows(path, "SELECT id, contract_id, promotion FROM referee_submissions")}
    out = []
    for row in C._rows(path, "SELECT id, contract, outcome, evidence, detail, proposed_at, finished_at, recurred_count FROM attempts "
                             "WHERE outcome IS NOT NULL ORDER BY finished_at DESC LIMIT 2000"):
        lesson = next(iter(C.known(lambda r=row: [_lesson(r, subs.get(r["id"]))])), None)
        if lesson:
            out.append(lesson)
    _cache[path] = (state, out)
    return out


def _elsewhere(it: Lesson, cluster: str) -> bool:
    return bool(cluster and it.cluster and it.cluster != cluster)


def about(workloads: list[tuple[str, str]], symptoms: set[str], limit: int = 3, now: float | None = None,
          cluster: str = "") -> list[Lesson]:
    """What to know before touching these workloads with this trouble: their own history first, then what the same trouble
    taught elsewhere. The same change on the same workload is told once, as it went last."""
    now, best = now or time.time(), {}
    for it in everything():
        here = not _elsewhere(it, cluster) and any(
            names.same(it.deployment, dep) and (not ns or it.namespace == ns) for ns, dep in workloads)
        shared = bool(it.symptoms & symptoms)
        if not here and not shared:
            continue
        if _elsewhere(it, cluster):
            it = replace(it, text=f"on cluster {it.cluster}, {it.text}")
        key = (it.cluster, it.namespace, it.deployment, it.parts)
        if key in best:
            continue  # newest first: an older test of the same change says less
        fade = 0.5 ** (max(0.0, now - it.at) / DAY / HALF_LIFE_DAYS)
        # its own history counts whatever the trouble was, but more when it was this one
        best[key] = (WEIGHT[it.result] * fade * ((3 if shared or not symptoms else 1.5) if here else 1), it)
    return [it for _, it in sorted(best.values(), key=lambda p: -p[0])[:limit]]


def failed_before(namespace: str, deployment: str, change: list[dict], cluster: str = "") -> Lesson | None:
    """The last time this very change was tried on this workload, when it failed then and nothing newer says otherwise."""
    mine = _parts([{"kind": "patch_container", "container_patch": c} for c in change])
    if not mine:
        return None
    for it in everything():
        if it.namespace == namespace and names.same(it.deployment, deployment) and mine <= it.parts and not _elsewhere(it, cluster):
            return it if it.result in FAILED and it.parts == mine else None
    return None


def when(it: Lesson, now: float | None = None) -> str:
    return f"{_ago(max(60.0, (now or time.time()) - it.at))} ago"
