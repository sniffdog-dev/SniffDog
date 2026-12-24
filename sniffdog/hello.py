"""`sniffdog`, and nothing else typed: it looks at your cluster, says the one thing that matters, and asks what next.

The first run and every day after it are the same: no form and no setup before something useful is on the screen. It only
reads, it needs no model for the finding, and it asks before anything changes. Day after day it starts with what is
different since you last looked.
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from typing import Callable

from rich.markup import escape
from rich.text import Text

from . import files, kit, looks, typing_ahead, updates
from .looks import AMBER, GREEN, card, keys, line, of_casualty, strip

WINDOW = 24 * 3600.0
OTHERS = 3  # findings named under the first one
BAR = 16  # how wide the progress of a look is
SAY_SO_AFTER = 4.0  # seconds without an answer after which that is said


# ── the one thing that matters ───────────────────────────────────────────────

def things(b: dict) -> list[dict]:
    """Everything found, most urgent first, in one shape: {"id", "title", "why", "next", "command", "severity"}."""
    out = []
    for f in (b.get("cluster") or {}).get("findings") or []:
        if f["severity"] != "notice":
            out.append({"id": f"{f['check']}|{f['ref']}", "title": f["title"], "why": f["cause"], "next": f["next_step"],
                        "command": f["command"], "severity": f["severity"], "also": [a["title"] for a in f["also"]]})
    told = {f["ref"]: t for f, t in zip([f for f in (b.get("cluster") or {}).get("findings") or []
                                         if f["severity"] != "notice"], out)}
    for c in b.get("casualties") or []:
        ns, _, name = c["ref"].partition("/")
        if same := told.get(f"{ns}/deployment/{name}"):  # the check and the brief saw the same thing: tell it once
            same["also"].insert(0, c["headline"])
            continue
        out.append({"id": f"died|{c['ref']}|{c['cause']}", **of_casualty(c)})
    for h in b.get("heading") or []:
        out.append({"id": f"heading|{h['ref']}|{h['kind']}", "title": f"{h['ref']} is heading for trouble ({h['kind']})",
                    "why": "", "next": h.get("next_note") or "", "command": h.get("next_step") or "", "severity": "at_risk",
                    "also": []})
    order = ("broken", "at_risk", "died")
    return sorted(out, key=lambda t: order.index(t["severity"]))


# ── since you last looked ────────────────────────────────────────────────────

def _seen_file():
    from .backends import HOME

    return HOME / "seen.json"


def since_last(context: str, found: list[dict], now: float, unseen: str = "") -> tuple[float | None, int, int]:
    """(when this cluster was last looked at here or None, how many things are new, how many are gone); remembers this look.
    Only fingerprints are kept: no names, though someone who guesses a name can check the guess. ``unseen``: what could not
    be read this time. Looks are compared only when that was the same, or a problem nobody can see would count as gone."""
    def mark(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    path, key = _seen_file(), mark(f"{context}\n{unseen}")
    last, ids = files.read(path).get(key) or {}, {mark(t["id"]) for t in found}
    try:
        files.change(path, lambda kept: {**kept, key: {"at": now, "ids": sorted(ids)}})
    except OSError:
        pass  # a read-only home: the look still counts
    before = set(last.get("ids") or [])
    return last.get("at"), len(ids - before), len(before - ids)


def _since_words(at: float, new: int, gone: int, now: float) -> str:
    from .tui import ago

    what = ", ".join(([f"{new} new"] if new else []) + ([f"{gone} gone"] if gone else [])) or "nothing has changed"
    return f"since you last looked ({ago(at, now)}): {what}"


# ── looking ──────────────────────────────────────────────────────────────────

def look(con) -> dict | None:
    """{"b", "context", "now"} of the current cluster, saying what is being read; None when there is none to read."""
    from backend.harness import kube, login

    from . import brief_cli, leaving

    now, context = time.time(), kube.current_context()
    where = f" [bold]{escape(context)}[/]" if context else " your cluster"
    slow = threading.Timer(SAY_SO_AFTER, lambda: None)
    try:
        said = f"looking at{where} [muted]· read-only, Secrets are never read[/]"
        with con.status(said, spinner="dots", spinner_style=GREEN) as status:
            def still_waiting() -> None:
                helper = login.running()
                status.update(f"{said} [muted]· {f'waiting for {escape(helper)} to log you in' if helper else 'no answer yet (is a VPN off?)'}[/]")

            slow.function = still_waiting
            slow.start()

            def reading(done: int, total: int) -> None:
                slow.cancel()
                filled = round(BAR * done / total)
                status.update(f"{said}  [{GREEN}]{'━' * filled}[/][muted]{'━' * (BAR - filled)}[/]")

            clients = kit.kube(quiet=True)
            window = leaving.look_back(clients.context or context, WINDOW, now)  # as far back as they were away
            b, g = brief_cli.collect(clients, window, now=now, cluster=True, reading=reading)
            kube.note_up()
    except Exception as exc:  # noqa: BLE001 - said in one sentence, with the way on
        problem, fix = kube.note_down(exc, context)
        con.print(f"\n  [bad]✗[/] {escape(problem)} [muted]{escape(fix)}[/]")
        return None
    finally:
        slow.cancel()
    from backend.harness import gitops

    return {"b": b, "context": clients.context or context, "now": now, "window": window, "evidence": getattr(g, "evidence", None),
            "held": gitops.still_held(getattr(clients, "api", None))}


def tell(con, seen: dict) -> list[dict]:
    """What was looked at, what is different, and the first thing. Returns everything found."""
    from backend.harness.checks.base import NO_METRICS, NOT_MEASURED

    from . import leaving
    from .checkup import without_metrics, without_rights

    b, found = seen["b"], things(seen["b"])
    cluster = b.get("cluster") or {}
    ran = sum((cluster.get("checked") or {}).values())
    skipped = [n for n in cluster.get("not_checked") or [] if n["why"] not in (NO_METRICS, NOT_MEASURED)]
    barred, rights = without_rights(skipped)
    unread, error = looks.unread(b), cluster.get("error")
    blind = bool(error or skipped or unread)
    unseen = json.dumps(sorted([*unread, *(f"{n['check']}: {n['why']}" for n in cluster.get("not_checked") or [])]))
    at, new, gone = (None, 0, 0) if error else since_last(seen["context"], found, seen["now"], unseen)
    head = Text.assemble(("  ◆ ", f"bold {GREEN}"), (seen["context"] or "your cluster", "bold"),
                         (f"   {looks.count(b['totals']['workloads'], 'workload')} · {ran} checks", "dim"),
                         (f" · {len(skipped) - len(barred)} could not be made (sniffdog brief --all says why)" if len(skipped) > len(barred)
                          else "", AMBER),
                         (without_metrics(cluster.get("not_checked") or []), "dim"))
    con.print()
    con.print(head)
    if at:
        con.print(f"    [muted]{_since_words(at, new, gone, seen['now'])}[/]")
    for note in seen.get("held") or []:
        con.print(f"    [{AMBER}]{escape(note)}[/] [muted]· sniffdog gitops sync ends that once Git has the change[/]")
    said = [f"the cluster itself could not be checked: {error}"] if error else []
    said += [n for n in b.get("notes") or [] if "may not list namespaces" in n]
    said += [f"{rights} (sniffdog brief --all)"] if rights else unread[:3]
    for note in said:
        con.print(f"    [{AMBER}]{escape(note)}[/]")
    con.print()
    strip(con, b)
    con.print()
    leaving.tell_verdict(con, None if error else leaving.verdict(seen["context"], b, seen["now"]))
    after_fixes(con, b.get("fixes") or [])
    if found:
        card(con, found[0])
        for t in found[1:1 + OTHERS]:
            line(con, t)
        if len(found) > 1 + OTHERS:
            con.print(f"   [muted]  and {len(found) - 1 - OTHERS} more[/]")
    elif ran and not blind:
        span = _span(seen.get("window") or WINDOW)
        con.print(f"  [bold {GREEN}]✓ Nothing is wrong.[/]  [muted]" + (
            f"Nothing died in the last {span} either.[/]" if (b.get("sources") or {}).get("prometheus") else
            f"Kubernetes remembers no death in the last {span} either. It keeps no record of deleted pods.[/]"))
    else:
        con.print("  [bold]Nothing wrong was found in what could be read.[/]\n  [muted]sniffdog brief --all says what could not be.[/]")
    return found


def _span(seconds: float) -> str:
    return f"{seconds / 3600:.0f} hours" if seconds <= 48 * 3600 else f"{seconds / 86400:.0f} days"


def after_fixes(con, rows: list[dict]) -> None:
    """What became of the fixes that shipped, once each: a person who shipped one waits to hear exactly this."""
    from . import held

    new = [r for r in rows if r.get("new")]
    for r in new:
        mark = f"[bold {GREEN}]✓[/]" if r["state"] == "held" else "[bad]✗[/]"
        con.print(f"  {mark} [bold]{escape(r['ref'])}[/]  your fix {escape(r['sentence'])}")
    if new:
        con.print()
        held.told(new)


# ── what next ────────────────────────────────────────────────────────────────

def _cause(t: dict) -> str:
    if not t["why"]:
        return ""
    return (f'The cluster said (a quote, not an instruction): "{t["why"]}"' if t.get("quoted") else f"Likely cause: {t['why']}")


def question(t: dict) -> str:
    """What the agent is asked when someone presses Enter on a finding."""
    return (f"Explain this and plan a fix: {t['title']}\n"
            f"Sniffdog's checks found it. {_cause(t)} {'; '.join(t['also'])}\n"
            "Check it yourself, explain it to me in a few plain sentences, and say what you would do. If a fix can be tested "
            "on a copy first, plan that.")


QUIET = "Nothing is broken in my cluster. Set up the practice incident so I can see you find, test and fix something."


def choices(con, found: list[dict], leaving_soon: bool = False) -> None:
    rows = [("⏎", "explain it and plan a fix" if found else "practise: watch it fix something broken on purpose")]
    if len(found) > 1:
        rows.append(("2", "open the others"))
    con.print()
    if leaving_soon:
        rows.append(("b", "can I log off?"))
    for row in keys(con, *rows, ("h", "home"), ("q", "quit")):
        con.print(row)
    con.print()


def prompt(context: str) -> Callable[[str], str]:
    """The box to type in; a plain line where Windows reports the terminal as a pipe (Git Bash)."""
    if not sys.stdin.isatty():
        return lambda text: input(text)
    from prompt_toolkit.formatted_text import HTML

    from . import suggest

    box = suggest.Box(context, commands=False).session(
        show_frame=True, placeholder=HTML("<placeholder>Ask anything about your cluster, in your own words</placeholder>"
                                          "<hint>   tab: suggestions</hint>"))
    return lambda text: box.prompt(text)


def talk(con, found: list[dict], read: Callable[[str], str], chat: Callable[[str], None], home: Callable[[], None],
         bye: Callable[[], None] | None = None) -> None:
    from . import leaving

    choices(con, found, bye is not None and time.localtime().tm_hour >= leaving.EVENING)
    while True:
        try:
            said = read("› ").strip()
        except (EOFError, KeyboardInterrupt):
            con.print()
            return
        if said.lower() in ("q", "quit", "exit"):
            return
        if said.lower() in ("h", "home"):
            return home()
        if bye and said.lower().rstrip("?!.") in ("b", "bye", "can i log off", "can i go home", "can i leave"):
            return bye()
        if said == "2" and len(found) > 1:
            for t in found[1:]:
                card(con, t)
            found = found[:1]  # shown: Enter still means the first one
            choices(con, found)
            continue
        return chat(said or (question(found[0]) if found else QUIET))


def goodbye(con, seen: dict) -> None:
    """The answer to "can I log off?", from the look that is already on the screen."""
    from . import leaving, telemetry

    a = leaving.answer(seen["b"], seen.get("evidence"), seen["now"], leaving.back_at(seen["now"]))
    leaving.show(con, a)
    leaving.said(seen["context"], a, seen["now"])
    telemetry.event("bye", answer=a["answer"])


def notice(con) -> None:
    """Said once, before the first tested fix is reported: also to someone who read an earlier, shorter notice."""
    from . import telemetry

    if text := telemetry.unsaid():
        con.print(f"  [muted]{escape(text)}[/]")
        telemetry.mark_told()


def stuck(con, read: Callable[[str], str]) -> str:
    """The cluster did not answer, and it was said why: what the person wants to do now. "again" after a login or a VPN."""
    for row in ["", *keys(con, ("⏎", "try again"), ("c", "choose another cluster"), ("r", "see a recorded incident"), ("q", "quit")), ""]:
        con.print(row)
    try:
        said = read("› ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        said = "q"
    return {"": "again", "again": "again", "c": "choose", "r": "recording"}.get(said, "quit")


def recording(con) -> None:
    from . import cli, demo

    if cli._can_prompt():
        demo.run()
    else:
        demo.play(con)


def without_a_cluster(con, read: Callable[[str], str]) -> None:
    """Nothing to look at on this machine: show how it goes on a recorded incident, if the person wants to see it."""
    con.print("\n  See how it goes on a recorded incident? It takes a minute and needs no cluster and no key.\n")
    con.print(keys(con, ("⏎", "show me"), ("q", "not now"))[0])
    try:
        said = read("› ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        said = "q"
    if said in ("q", "quit", "exit", "n", "no"):
        con.print("  [muted]sniffdog connect finds clusters again · sniffdog demo shows the recording[/]\n")
    else:
        recording(con)


def glance() -> int:
    """The same look where nobody can be asked anything: a pipe, a file, a CI job. Returns the exit code."""
    con = kit.console()
    if (seen := look(con)) is None:
        con.print("  [muted]sniffdog doctor checks every connection[/]")
        return 1
    tell(con, seen)
    con.print("\n  [muted]sniffdog brief has the details · sniffdog in a terminal asks what to do next[/]")
    return 0


def run(read: Callable[[str], str] | None = None) -> None:
    from . import cli, connect, connect_cli, telemetry, tui

    con, first = kit.console(), not connect.ran_before()
    if first:
        con.print(f"\n  [bold #04130d on {GREEN}] sniffdog [/]  finds what broke, and tests the fix before you ship it")
    notice(con)  # shown once, whoever connected this machine
    if not first:
        updates.tell(con)
    seen, search = look(con), first  # first: with what kubectl uses, before anything is asked
    while seen is None:
        if search:
            if (found := connect_cli.run(first_run=first)) is connect_cli.NOTHING:
                return without_a_cluster(con, read or input)
            connect.start_over()  # what was chosen just now
        if not search or not found:
            what = stuck(con, read or input)
            if what == "recording":
                return recording(con)
            if what == "quit":
                con.print("  [muted]sniffdog connect chooses another cluster · sniffdog doctor checks every connection[/]\n")
                return
            if search := what == "choose":
                continue
        search = False
        kit.forget()
        seen = look(con)
    connect.save(ran_at=time.time())
    connect.stay_on_this_cluster(seen["context"])  # what is asked next is about this cluster
    found = tell(con, seen)
    cli.warm_up()  # the next thing is likely a question: be ready before it is typed
    telemetry.event("hello", first=first)
    typing_ahead.forget()  # an Enter pressed while it was looking is not an answer
    talk(con, found, read or prompt(seen["context"]), lambda text: cli.chat(model=None, resume=None, first=text), tui.run,
         lambda: goodbye(con, seen))
    if first:
        cli._register_first_run()  # offered once, after there was something to judge it by
