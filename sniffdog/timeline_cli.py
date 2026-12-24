"""`sniffdog brief --timeline`: what happened, in order: what died (the black box) and what Sniffdog did about it (the journal).

    sniffdog brief --timeline                 # the last 12 hours
    sniffdog brief --timeline --since 3d -n shop

It is the story of a shift: the base of a handover, or of a postmortem's timeline. It reads the journal and the
black box, so it works without a cluster; on a team (`sniffdog login`) the journal includes what teammates did,
each line saying who.
"""

from __future__ import annotations

import json
import time
from typing import Optional

import typer
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import kit

# kind -> (mark, style, short label)
MARKS = {
    "death": ("●", "bad", "died"),
    "rollout": ("▲", "change", "rolled out"),
    "try.armed": ("▲", "change", "changed"),
    "try.kept": ("✓", "ok", "kept"),
    "try.undone": ("↺", "change", "undone"),
    "try.auto_undone": ("↺", "bad", "undone automatically"),
    "try.expired": ("↺", "change", "time ran out"),
    "try.failed": ("✗", "bad", "undo failed"),
    "referee.tried": ("▲", "change", "tried on some pods"),
    "referee.shipped": ("▲", "change", "shipped"),
    "referee.held": ("✓", "ok", "held"),
    "referee.back": ("✗", "bad", "did not hold"),
    "referee.undone": ("↺", "change", "put back"),
    "referee.failed": ("✗", "bad", "undo failed"),
    "tune.started": ("≈", "read", "tuning"),
    "tune.result": ("≈", "accent", "tuned"),
    "sandbox.up": ("◇", "read", "sandbox"),
    "sandbox.submit": ("◆", "accent", "sent to the referee"),
    "sandbox.down": ("◇", "muted", "sandbox closed"),
    "learned": ("✦", "accent", "Sniffdog learned"),
    "learned.undone": ("↺", "muted", "lesson undone"),
}


def events(since: float, namespaces: list[str] | None = None) -> list[dict]:
    """Journal entries and recorded deaths, merged and in time order."""
    from backend.harness import journal

    from . import blackbox as B

    out = []
    for e in journal.read(since):
        if namespaces and e["namespace"] not in namespaces:
            continue
        out.append({"at": e["at"], "kind": e["kind"], "ref": e["ref"], "workload": f"{e['namespace']}/{e['workload']}"
                    if e["workload"] else e["namespace"], "words": e["words"], "by": e.get("by") or ""})
    store = B.Store.existing()
    if store is not None:
        for d in store.deaths(since, namespaces):
            exit_code = f" (exit {d['exit_code']})" if d.get("exit_code") not in (None, 0) else ""
            logs = len(d.get("logs") or [])
            out.append({"at": d.get("at"), "kind": "death", "ref": "",
                        "workload": f"{d['namespace']}/{d.get('workload') or d['pod']}",
                        "words": f"{d.get('reason') or 'died'}{exit_code}"
                                 + (f", {logs} log lines kept" if logs else "")})
    return sorted(out, key=lambda e: e["at"] or 0)


SAME = 120.0  # seconds within which a rollout belongs to the change of Sniffdog's that began it


def read_sets(namespaces: list[str] | None = None) -> list[dict]:
    """The ReplicaSets of the cluster: they remember every rollout, whoever began it. Empty where they can't be read."""
    from backend.harness import views

    try:
        apps = kit.kube(quiet=True).apps
        lists = [apps.list_namespaced_replica_set(ns) for ns in namespaces] if namespaces else [apps.list_replica_set_for_all_namespaces()]
        return [i for read in lists for i in views.as_dict(read).get("items") or []]
    except Exception:  # noqa: BLE001 - no cluster, no right to list them: then only what was recorded is told
        return []


def with_rollouts(ours: list[dict], sets: list[dict], since: float) -> list[dict]:
    """What was recorded and every rollout, in time order, each change once."""
    from . import alibi

    began = [(e["workload"], e["at"] or 0) for e in ours if e["kind"].startswith(("try.", "referee."))]
    theirs = [{"at": r["at"], "kind": "rollout", "ref": "", "workload": f"{r['namespace']}/{r['deployment']}",
               "words": ", ".join(r["words"]) if r["previous_hash"] else "first version on record", "by": ""}
              for r in alibi.rollouts(sets, since)]
    theirs = [r for r in theirs if not any(w == r["workload"] and abs(r["at"] - at) <= SAME for w, at in began)]
    return sorted([*ours, *theirs], key=lambda e: e["at"] or 0)


def found(since: float, namespaces: list[str] | None = None, *, cluster: bool = False) -> tuple[list[dict], str]:
    """``events``, with ``cluster`` also everybody's rollouts, and a word when the name given is not a namespace: a service's name finds that service, and a namespace with
    nothing in it says where something was recorded. "Nothing changed" must not come from a name in the wrong place."""
    def all_of(where: list[str] | None) -> list[dict]:
        return with_rollouts(events(since, where), read_sets(where), since) if cluster else events(since, where)

    rows = all_of(namespaces)
    if rows or not namespaces:
        return rows, ""
    rows, names = all_of(None), {n.lower() for n in namespaces}
    theirs = [r for r in rows if "/" in r["workload"] and r["workload"].split("/", 1)[1].lower() in names]
    if theirs:
        where = ", ".join(sorted({r["workload"] for r in theirs}))
        return theirs, f"no namespace called {', '.join(namespaces)} has anything recorded; these are for {where}"
    others = sorted({r["workload"].split("/", 1)[0] for r in rows if r["workload"]})
    return [], f"nothing recorded in {', '.join(namespaces)}; something was recorded in: {', '.join(others[:8])}" if others else ""


def timeline(since: str = typer.Option("12h", "--since", help="how far back: 90m, 12h, 3d (up to 14d)"),
             namespace: Optional[list[str]] = typer.Option(None, "--namespace", "-n", help="only these namespaces"),
             as_json: bool = typer.Option(False, "--json")):
    """What happened, in order: every rollout, what died, and every change, tune and sandbox Sniffdog ran (on a team, everyone's)."""
    con = kit.console()
    window = kit.duration(since, 60, 14 * 86400)
    now = time.time()
    rows, note = found(now - window, namespace or None, cluster=True)
    from backend.harness import journal

    from .addons import me

    here = me()
    unreached = journal.last_read["team"] and not journal.last_read["reached"]
    if as_json:
        typer.echo(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        con.print(f"Nothing recorded in the last {escape(since)}. Deaths are recorded while "
                  "[accent]sniffdog brief --live[/] runs; changes, tunes and sandboxes as you use them.")
        if note:
            con.print(f"[muted]{escape(note[0].upper() + note[1:])}.[/]")
        return
    if note:
        con.print(f"\n  [muted]{escape(note[0].upper() + note[1:])}.[/]")
    from .brief_cli import window_words

    con.print(f"\n  [bold]{escape(window_words(window))}[/]  [muted]{len(rows)} events[/]\n")
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 1))
    t.add_column(style="muted", no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(overflow="fold")
    day = None
    for e in rows:
        today = time.strftime("%a %b %d", time.localtime(e["at"]))
        if today != day and window > 20 * 3600:
            t.add_row("", "", Text(today, style="bold"), "")
            day = today
        mark, style, label = MARKS.get(e["kind"], ("·", "muted", e["kind"]))
        ref = f"  [muted]{escape(e['ref'])}[/]" if e.get("ref") else ""
        who = f"[muted]@{escape(e['by'])}[/] " if e.get("by") and e["by"] != here and e["kind"] != "death" else ""
        t.add_row(time.strftime("%H:%M", time.localtime(e["at"])), Text(mark, style=style),
                  Text(e["workload"] or "", style="bold"), Text.from_markup(who + escape(e["words"]) + ref))
    from rich.padding import Padding

    con.print(Padding(t, (0, 0, 0, 2)))
    deaths = sum(1 for e in rows if e["kind"] == "death")
    open_ = {e["ref"] for e in rows if e["kind"] == "try.armed"} - {
        e["ref"] for e in rows if e["kind"].startswith("try.") and e["kind"] != "try.armed"}
    tail = []
    if deaths:
        tail.append(f"{deaths} death{'s' if deaths != 1 else ''}")
    if open_:
        tail.append(f"{len(open_)} change{'s' if len(open_) != 1 else ''} still on an undo timer "
                    f"({', '.join(sorted(open_))})")
    if unreached:
        tail.append("the team server did not answer: teammates' entries show once it is back")
    if tail:
        con.print("\n  [muted]" + escape(" · ".join(tail)) + "[/]")
    con.print()


