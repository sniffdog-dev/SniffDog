"""A workload's name as people, agents and the records write it: "checkout", "statefulset/db", {"kind": "StatefulSet",
"name": "db"}. The harness has the whole of it (``backend.harness.kinds``); this is what the quick checks need, which run
on every edit and must not load the harness for it."""

from __future__ import annotations

KINDS = {"statefulset": "StatefulSet", "daemonset": "DaemonSet"}
SHORT = {"sts": "statefulset", "statefulsets": "statefulset", "ds": "daemonset", "daemonsets": "daemonset"}


def target_of(workload: dict | None) -> str:
    """The one text a workload goes by, from what a submission says; "" when it says none."""
    said = workload or {}
    for kind in KINDS:
        if said.get(kind):
            return f"{kind}/{said[kind]}"
    name = str(said.get("deployment") or said.get("name") or "")
    kind = str(said.get("kind") or "").strip().lower().split(".", 1)[0]
    kind = SHORT.get(kind, kind)
    return f"{kind}/{name}" if kind in KINDS and name and "/" not in name else name


def plain(target: str | None) -> str:
    return str(target or "").rpartition("/")[2]


def same(one: str | None, other: str | None) -> bool:
    """Whether two names may mean the same workload: a bare one is a Deployment's, and also how an agent writes the name of a
    StatefulSet it has not looked at."""
    a, b = str(one or ""), str(other or "")
    return bool(a) and (a == b or ("/" not in a or "/" not in b) and plain(a) == plain(b))


def where(namespace: str | None, target: str | None) -> str:
    """The workload as a person reads it: "shop/checkout", "StatefulSet shop/db"."""
    kind, _, name = str(target or "").rpartition("/")
    return f"{KINDS[kind]} {namespace}/{name}" if kind in KINDS else f"{namespace}/{target}"
