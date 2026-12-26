"""The whole cluster, checked: read everything the checks need once, and run them.

It only reads, and never reads Secrets. What could not be read is said: those checks count as not checked, never as fine."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from . import cluster
from .checks.base import METRICS, NO_RIGHT, RESOURCES, WHOLE, Report, Snapshot, run

PAGE = 500
READERS = 8  # requests at once: quick on a big cluster, still gentle on its API server
_SYSTEM = re.compile(r"^(kube-.*|.*-system|local-path-storage)$")


def _list(api, path: str) -> list[dict]:
    """Every page of one list. A page that fails fails the list: half the pods must not pass for all of them."""
    items: list[dict] = []
    token = ""
    while True:
        page = cluster.get_json(api, path, [("limit", str(PAGE))] + ([("continue", token)] if token else []))
        for item in page.get("items") or []:
            (item.get("metadata") or {}).pop("managedFields", None)  # often half of the object, and never needed
            items.append(item)
        token = (page.get("metadata") or {}).get("continue") or ""
        if not token:
            return items


def _why(exc: Exception) -> str:
    code = getattr(exc, "status", None)
    if code in (401, 403):
        return NO_RIGHT
    if code == 404:
        return "this cluster does not have it"
    if code:
        return f"the API server said {code}"
    return "no answer in time" if "timeout" in type(exc).__name__.lower() else "could not be read"


def snapshot(api, prom=None, now: float | None = None, names: list[str] | None = None) -> Snapshot:
    """What every check needs, read at once. Raises only when nothing at all could be read. ``names``: the namespaces to read
    one by one when the account may not read all of them at once."""
    names = names or []
    snap = Snapshot(now=now or time.time(), only=tuple(names), prometheus=prom is not None)

    def objects(key: str, path: str) -> list[dict]:
        try:
            return _list(api, path)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) != 403 or key in WHOLE or not names:
                raise
        group, _, plural = path.rpartition("/")
        got, refused = [], None
        for ns in names:
            try:
                got.append(_list(api, f"{group}/namespaces/{ns}/{plural}"))
            except Exception as exc:  # noqa: BLE001
                refused = exc
        if not got:
            raise refused
        snap.partial.add(key)
        return [item for items in got for item in items]

    def health() -> None:
        for line in cluster.get(api, "/readyz", [("verbose", "")])[1].decode("utf-8", "replace").splitlines():
            if line[:3] in ("[+]", "[-]"):
                name, _, said = line[3:].partition(" ")
                snap.health[name] = said.strip()

    def clock() -> None:
        before, said, after = time.time(), cluster.server_time(api), time.time()
        if said is not None:
            snap.server_now = snap.now + said - (before + after) / 2

    def metric(name: str) -> None:
        if got := prom.query(METRICS[name]):
            snap.metrics[name] = got

    try:  # first, alone: a cluster that is gone is noticed after one timeout, not after all of them
        snap.version = str(cluster.get_json(api, "/version", timeout=10).get("gitVersion") or "")
    except cluster.ApiError:
        pass
    with ThreadPoolExecutor(READERS) as pool:
        lists = {key: pool.submit(objects, key, path) for key, (path, _) in RESOURCES.items()}
        extra = [pool.submit(health), pool.submit(clock)] + ([pool.submit(metric, m) for m in METRICS] if prom is not None else [])
    failed: Exception | None = None
    for key, got in lists.items():
        try:
            snap.objects[key] = got.result()
        except Exception as exc:  # noqa: BLE001 - every check says itself what it can't do without
            if RESOURCES[key][1] and getattr(exc, "status", None) == 404:
                snap.objects[key] = []  # an add-on this cluster doesn't have
                continue
            failed = exc
            snap.missing[key] = _why(exc)
    if failed is not None and not snap.objects:
        raise failed
    for e in extra:
        e.exception()  # health and metrics are extras: the checks work without them
    return snap


def only_for(report: Report, namespaces: list[str]) -> Report:
    """The findings that matter to these namespaces: their own, and the cluster's (nodes, DNS, the system namespaces)."""
    if not namespaces:
        return report

    def matters(found: list[str]) -> bool:
        return not found or any(n in namespaces or _SYSTEM.match(n) for n in found)

    return replace(report, findings=[f for f in report.findings if matters(f.namespaces)])


def check(api, prom=None, namespaces: list[str] | None = None, areas: list[str] | None = None, fallback: str = "default") -> Report:
    """Read the cluster once and run the checks. ``fallback``: the namespace to read when all of them may not be read."""
    return only_for(run(snapshot(api, prom, names=namespaces or [fallback]), areas or None), namespaces or [])
