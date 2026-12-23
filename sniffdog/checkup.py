"""The whole cluster, checked: read everything the checks need once, run them, and show what is wrong and why.

It only reads, and never reads Secrets. What could not be read is said: those checks count as not checked, never as
fine. The checks themselves are in ``backend/harness/checks``.
"""

from __future__ import annotations

import itertools
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from rich.markup import escape

from backend.harness import kube
from backend.harness.casualties import is_system
from backend.harness.checks.base import AREAS, METRICS, NO_METRICS, NOT_MEASURED, RESOURCES, Report, Snapshot, run

from . import looks

PAGE = 500
TIMEOUT = 15.0
READERS = 8  # requests at once: quick on a big cluster, still gentle on its API server
SHOWN = 5  # findings the brief shows before "N more"


def _list(api, path: str) -> list[dict]:
    """Every page of one list. A page that fails fails the list: half the pods must not pass for all of them."""
    items: list[dict] = []
    token = ""
    while True:
        page = kube.get_json(api, path, timeout=TIMEOUT,
                             params=[("limit", str(PAGE))] + ([("continue", token)] if token else []))
        for item in page.get("items") or []:
            (item.get("metadata") or {}).pop("managedFields", None)  # often half of the object, and never needed
            items.append(item)
        token = (page.get("metadata") or {}).get("continue") or ""
        if not token:
            return items


def _why(exc: Exception) -> str:
    code = getattr(exc, "status", None)
    if code in (401, 403):
        return "no permission"
    if code == 404:
        return "this cluster does not have it"
    if code:
        return f"the API server said {code}"
    return "no answer in time" if "timeout" in type(exc).__name__.lower() else "could not be read"


def snapshot(clients, prom=None, now: float | None = None, reading=None) -> Snapshot:
    """What every check needs, read at once. Raises only when nothing at all could be read.
    ``reading(done, total)`` is told each time one kind of object has been read."""
    snap = Snapshot(now=now or time.time())
    api = clients.api

    def health() -> None:
        _, body = kube.request(api, "GET", "/readyz", params=[("verbose", "")], timeout=TIMEOUT)
        for line in body.decode("utf-8", "replace").splitlines():
            if line[:3] in ("[+]", "[-]"):
                name, _, said = line[3:].partition(" ")
                snap.health[name] = said.strip()

    def metric(name: str) -> None:
        if got := prom.query(METRICS[name]):
            snap.metrics[name] = got

    try:  # first, alone: a cluster that is gone is noticed after one timeout, not after all of them
        snap.version = str(kube.get_json(api, "/version", timeout=10).get("gitVersion") or "")
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) is None:
            raise
    def clock() -> None:
        before, said, after = time.time(), kube.server_time(api, timeout=10), time.time()
        if said is not None:  # as of ``now``, like everything else in the snapshot
            snap.server_now = snap.now + said - (before + after) / 2

    with ThreadPoolExecutor(READERS) as pool:
        lists = {key: pool.submit(_list, api, path) for key, (path, _) in RESOURCES.items()}
        if reading is not None:
            count = itertools.count(1)
            for f in lists.values():
                f.add_done_callback(lambda _: reading(next(count), len(lists)))
        extra = [pool.submit(health), pool.submit(clock)]
        extra += [pool.submit(metric, m) for m in METRICS] if prom is not None else []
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
        e.exception()  # health and metrics are extras: checks work without them
    return snap


def check(clients, prom=None, now: float | None = None, namespaces: list[str] | None = None, reading=None) -> Report:
    return only_for(run(snapshot(clients, prom, now, reading)), namespaces)


def only_for(report: Report, namespaces: list[str] | None) -> Report:
    """The findings that matter to these namespaces: their own, and the cluster's (nodes, DNS, the system namespaces)."""
    if not namespaces:
        return report

    def matters(found: list[str]) -> bool:
        return not found or any(n in namespaces or is_system(n) for n in found)

    return replace(report, findings=[f for f in report.findings if matters(f.namespaces)])


def _fix_words(fix: dict) -> str:
    """A finding's ready fix in a few words."""
    workload = f"{fix['workload']['namespace']}/{fix['workload']['deployment']}"
    if "rollback" in fix:
        return f"roll {workload} back to its previous revision"
    service = fix["service"]
    if service.get("selector"):
        return f"service {service['name']}: selector " + ",".join(f"{k}={v}" for k, v in service["selector"].items())
    return f"service {service['name']}: " + ", ".join(f"port {p['port']} to {p['target_port']}"
                                                      for p in service["ports"])


def without_metrics(not_checked: list[dict]) -> str:
    """The checks that found no metrics to read, in words: no Prometheus, or one that does not collect them."""
    need = sum(n["why"] == NO_METRICS for n in not_checked)
    unmeasured = sum(n["why"] == NOT_MEASURED for n in not_checked)
    return (f" · {need} more need Prometheus" if need else "") + (
        f" · {unmeasured} {'has' if unmeasured == 1 else 'have'} no data in your Prometheus" if unmeasured else "")


def render(console, report: dict, *, everything: bool = False) -> None:
    """What is wrong in the cluster, worst first: one thing, why, and the next step."""
    found, ran = report["findings"], sum(report["checked"].values())
    shown = found if everything else [f for f in found if f["severity"] != "notice"][:SHOWN]
    skipped = list(dict.fromkeys(AREAS[n["area"]] for n in report["not_checked"]
                                 if n["why"] not in (NO_METRICS, NOT_MEASURED)))
    unchecked = (f" · not checked: {', '.join(skipped)}" if skipped else "") + without_metrics(report["not_checked"])
    if not ran:
        console.print(f"\n  [change]the cluster itself could not be checked{unchecked}[/]")
        return
    if not found and skipped:
        console.print(f"\n  [muted]the cluster itself: {ran} checks found nothing wrong in what could be read{unchecked}[/]")
        return
    if not found:
        console.print(f"\n  [ok]✓[/] [muted]the cluster itself: {ran} checks found nothing wrong{unchecked}[/]")
        return
    console.print(f"\n  [muted]the cluster itself[/] [muted]({ran} checks{unchecked})[/]")
    for i, f in enumerate(shown):
        if f["severity"] == "notice":
            console.print(f"   [muted]· {escape(f['title'])}[/]")
        elif i == 0 or everything:
            looks.card(console, looks.of_finding(f), everything)
            for fact in f["evidence"] if everything else []:
                console.print(f"       [muted]{escape(fact)}[/]")
        else:
            looks.line(console, looks.of_finding(f))
            console.print(f"     [muted]{escape(f['next_step'])}[/]")
        if f.get("fix") and f["severity"] != "notice":
            console.print(f"     [muted]ready fix: {escape(_fix_words(f['fix']))}. Ask `sniffdog chat` to make it: "
                          "it waits for your yes, and can be undone.[/]")
    if len(found) > len(shown):
        console.print(f"    [muted]{len(found) - len(shown)} more: sniffdog brief --all[/]")
