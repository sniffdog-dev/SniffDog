"""`sniffdog referee`: let any AI agent submit fixes, and read every verdict as one card."""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import Optional

import typer
from rich.markup import escape

from . import suggest

referee_app = typer.Typer(help="Grade other agents' fixes: proven on a copy of the service before production.",
                          no_args_is_help=True)

EXAMPLE = {"workload": {"namespace": "shop", "deployment": "checkout"},
           "change": [{"container": "app", "env": {"POOL_SIZE": "20"}}],
           "claim": {"metric": "error_rate", "direction": "down", "min_effect_pct": 15}}


def _env():
    from .backends import get_backend
    from .cli import _run, console

    return _run(get_backend), console, _run


@referee_app.command()
def connect(name: str = typer.Argument(..., help="a short name for the agent, e.g. bits, seer, claude"),
            namespace: Optional[list[str]] = typer.Option(None, "--namespace", help="limit it to these namespaces")):
    """Register an agent and print ready-to-paste setup for it."""
    from .backends import CLIError
    from .clients import agent_name

    b, con, run = _env()
    name = agent_name(name) or name

    def register() -> dict:
        try:
            return b.create_agent(name, namespace or None)
        except CLIError as e:
            if b.mode != "local" or namespace or "already exists" not in str(e):
                raise
            return {"handle": f"agent:{name}"}  # connected before, or by the plugin: the setup can be printed again

    agent = run(register)
    handle = agent["handle"]
    short = handle.removeprefix("agent:")
    con.print(f"[ok]✓[/] connected [bold]{escape(handle)}[/]"
              + (f"  [muted](namespaces: {escape(', '.join(namespace))})[/]" if namespace else ""))
    team = b.mode != "local"
    if team:
        con.print(f"\n[bold]Its key[/] (shown once; store it in the agent's secret manager):\n  {agent['token']}")
        con.print("[muted]The agent's fixes run on the machine it runs on, with that machine's cluster access; the "
                  "key only shares its records with the team.[/]")
    if _print_setups(con, short, {"SNIFFDOG_SERVER_URL": b.server, "SNIFFDOG_AGENT_KEY": "<key>"} if team else {}):
        return
    con.print("\n[bold]From a script[/]" + (" on a machine with cluster access:" if team else ":"))
    con.print("  " + (f"SNIFFDOG_SERVER_URL={b.server} SNIFFDOG_TOKEN=<key> " if team else "")
              + f"sniffdog referee submit fix.json --agent {escape(short)}", soft_wrap=True)
    con.print("\n[bold]fix.json[/] [muted](only workload and change are required)[/]:")
    from rich.syntax import Syntax

    con.print(Syntax(json.dumps(EXAMPLE, indent=2), "json", theme="ansi_dark", background_color="default",
                     padding=(0, 2)))
    con.print("\n[muted]Agents can submit fixes; only a person can approve the test or the promotion.[/]")


def _print_setups(con, name: str, keys: dict[str, str]) -> bool:
    """What to paste where: for the client the agent is named after (then True), else for all of them. ``keys``: the team's
    address and the agent's key, on a team."""
    from . import clients

    mine = clients.NAMES.get(name)
    if mine in (None, "Claude Code"):
        con.print("\n[bold]Claude Code[/]: install the plugin (it adds a guard that stops untested changes)"
                  + (", then set its Team address and Team agent key (/plugin, sniffdog, configure):" if keys else ":"))
        con.print("  /plugin marketplace add sniffdog-dev/sniffdog_plugin")
        con.print("  /plugin install sniffdog@sniffdog")
        if keys:
            con.print(f"  Team address: {escape(keys['SNIFFDOG_SERVER_URL'])}", soft_wrap=True)
        env = "".join(f"--env {k}={v} " for k, v in keys.items())
        con.print(f"  [muted]or only the tools:[/] claude mcp add sniffdog {escape(env)}-- sniffdog mcp --agent {escape(name)}", soft_wrap=True)
    others, shown = [s for s in clients.setups(name, clients.environment(keys)) if mine in (None, s.client)], set()
    for setup in others:
        if setup.text in shown:
            continue
        shown.add(setup.text)
        con.print()
        for o in [o for o in others if o.text == setup.text]:  # clients that take the same text share it
            con.print(f"[bold]{o.client}[/]: " + (f"in {escape(o.where)}" if o.where else "run")
                      + (f"  [muted]({escape(o.note)})[/]" if o.note else ""), soft_wrap=True, highlight=False)
        for line in setup.text.splitlines():
            con.print(f"  {escape(line)}", soft_wrap=True, highlight=False)
    if others:
        con.print("\n[muted]If a file lists other servers already, add only the sniffdog part. Then restart the client. Each test waits for "
                  "your yes: the agent gives you a command for your terminal.[/]")
    if mine:
        con.print("[muted]For another client: sniffdog referee connect <cursor, vscode, windsurf, codex or gemini>[/]")
    return bool(mine)


def _card(b, con, run, sid: str) -> None:
    from .ui import verdict_card

    con.print(verdict_card(run(lambda: b.referee_view(sid))))


@referee_app.command()
def submit(path: Path = typer.Argument(..., exists=True, dir_okay=False, help="the fix as JSON (see `connect`)"),
           agent: Optional[str] = typer.Option(None, "--agent", help="which connected agent this fix is from")):
    """Submit a fix to be proven on a copy of the workload. Production is not touched."""
    b, con, run = _env()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        con.print(f"[red]error:[/] {escape(str(path))} is not valid JSON ({escape(str(e))})")
        raise typer.Exit(1) from None
    result = run(lambda: b.referee_submit(payload, agent))
    _card(b, con, run, result["submission_id"])
    claim = (result.get("defaults") or {}).get("claim")
    if claim:
        why = (result["defaults"].get("why") or "no claim given")
        on = "" if "why" in result["defaults"] else ": judging on whether the workload becomes healthy" if claim["metric"] == "health" else (
            f": judging on {claim['metric'].replace('_', ' ')} going {claim['direction']} by at least {claim['min_effect_pct']:g}%")
        con.print(f"  [muted]{escape(why)}{on}[/]")
    git = result.get("git") or {}
    if git.get("branch"):
        con.print(f"  [muted]committed to its own branch {escape(git['branch'])}; nothing pushed until proven[/]")
    elif git.get("note"):
        con.print(f"  [muted]git: {escape(git['note'])}[/]")


@referee_app.command()
def status(submission_id: str = typer.Argument(..., autocompletion=suggest.shell_submissions)):
    """A submission's verdict card."""
    b, con, run = _env()
    _card(b, con, run, submission_id)


@referee_app.command()
def approve(submission_id: str = typer.Argument(..., autocompletion=suggest.shell_waiting),
            yes: bool = typer.Option(False, "--yes", help="don't ask again before a change to the deployment itself"),
            copies: Optional[int] = typer.Option(None, "--copies", min=2, max=5, help="test a change again that a test could not "
                                                                                     "settle, on this many copies a side")):
    """Gate 1: run the test on a copy, which receives live traffic. The deployment itself is not changed, except where a
    copy would do harm: there some of its own pods get the change first, or all of them (and you are asked first)."""
    from .backends import on_its_cluster
    from .cli import _require_person, _unattended

    _require_person("approving a test")
    b, con, run = _env()
    if not _unattended():
        from . import hello

        hello.notice(con)
    if copies:
        again = run(lambda: b.referee_again(submission_id, copies))
        submission_id = again["submission_id"]
        con.print(f"[muted]the same change once more, as {escape(submission_id)}[/]")
        if again["status"] == "blocked":
            _card(b, con, run, submission_id)
            raise typer.Exit(1)
    view = run(lambda: b.referee_view(submission_id))
    run(lambda: on_its_cluster(b, submission_id))
    if view.get("on_copy") is False:
        from backend.harness.wording import part_lines

        _show_change(b, con, run, submission_id)
        for line in part_lines(view["part"]) if view.get("part") else [
                f"This is applied to the {view.get('noun') or 'deployment'} itself, not to a copy. It is undone if it does not help."]:
            con.print(f"[change]{escape(line)}[/]")
        if not yes and not _agreed("Start?" if view.get("part") else "Apply it?", "apply it"):
            con.print("not applied: nothing was changed")
            raise typer.Exit(1)
        with _testing(b, con, run, submission_id):
            run(lambda: b.referee_approve(submission_id, changes_production=True))
    else:
        from backend.harness.wording import another_version, copies_line

        _known_already(con, view)
        contract = run(lambda: b.referee_contract(submission_id))
        lasts = max((e.get("within_seconds") or 0 for e in contract.get("expectations") or []), default=0) // 60 + 1
        con.print(f"[muted]{escape(copies_line(view.get('copies')).replace('tested on', 'To be tested on', 1))}. The answer takes about "
                  f"{lasts} minutes, or less.[/]")
        if other := another_version(contract):
            con.print(f"[muted]{other}[/]")
        with _testing(b, con, run, submission_id):
            run(lambda: b.referee_approve(submission_id))
    _card(b, con, run, submission_id)


@contextlib.contextmanager
def _testing(b, con, run, sid: str):
    """A test takes minutes: how far it is, and after ctrl-c what became of it."""
    from rich.text import Text

    from . import looks, race
    from .ui import ACCENT, _Now

    began, seen = time.monotonic(), {"at": 0.0, "rows": []}

    def now() -> Text:
        gone = int(time.monotonic() - began)
        if time.monotonic() - seen["at"] >= 1:  # its picture is a file: read once a second
            seen["at"] = time.monotonic()
            with contextlib.suppress(Exception):
                r = race.find(sid)
                seen["rows"] = ([] if r is None else looks.race(r, con.width - 4) if r.get("points")
                                else [Text(f"  {race.standing(r)}", style="muted")])
        text = Text(f"testing, {gone // 60}m {gone % 60:02d}s · ctrl-c stops it and cleans up", style="muted")
        for row in seen["rows"]:
            text.append("\n").append_text(row)
        return text

    try:
        with con.status(_Now(now), spinner="dots", spinner_style=ACCENT):
            yield
    except KeyboardInterrupt:
        _card(b, con, run, sid)
        raise typer.Exit(130) from None


def _show_change(b, con, run, sid: str) -> None:
    """The exact change, before a question about it."""
    from backend.harness.wording import change_lines

    for line in change_lines(run(lambda: b.referee_contract(sid))):
        con.print(escape(line))
    _known_already(con, run(lambda: b.referee_view(sid)))


def _known_already(con, view: dict) -> None:
    """What the records said against the change before it was tested."""
    for said in view.get("objections") or []:
        con.print(f"[change]▲ Known already:[/] {escape(' '.join(str(said).split()))}")


def _agreed(question: str, deed: str) -> bool:
    """A person's yes to a change of the deployment itself. A pipeline told to approve unattended is not asked."""
    from .cli import _can_prompt, _code, _unattended

    if _unattended():
        return True
    if _can_prompt():
        return typer.confirm(question)
    code = _code()  # Git Bash: what was typed early can't be dropped, so "y" alone is not enough
    return typer.prompt(f"type {code} to {deed}", default="", show_default=False).strip().lower() == code


@referee_app.command()
def promote(submission_id: str = typer.Argument(..., autocompletion=suggest.shell_shippable),
            yes: bool = typer.Option(False, "--yes", help="don't ask again before changing the deployment")):
    """Gate 2: send a proven fix to production (or open its pull request when Git owns the workload). You are shown the
    change and asked first."""
    from .backends import on_its_cluster
    from .cli import _require_person

    _require_person("promoting a fix")
    b, con, run = _env()
    view = run(lambda: b.referee_view(submission_id))
    run(lambda: on_its_cluster(b, submission_id))
    # anything else is refused by the referee with its reason: there is nothing to ask about
    if view.get("outcome") == "confirmed" and (view.get("on_copy") is not False or view.get("part")) and not view.get("promotion"):
        from backend.harness.wording import ship_lines

        _show_change(b, con, run, submission_id)
        for line in [*ship_lines(view["part"]), "Where Git owns the workload, it opens a pull request instead."] if view.get(
                "part") else ["This changes the deployment itself. Where Git owns the workload, it opens a pull request instead."]:
            con.print(f"[change]{escape(line)}[/]")
        if not yes and not _agreed("Promote it?", "promote it"):
            con.print("not promoted: nothing was changed")
            raise typer.Exit(1)
    run(lambda: b.referee_promote(submission_id))
    _card(b, con, run, submission_id)


@referee_app.command()
def reject(submission_id: str = typer.Argument(..., autocompletion=suggest.shell_open), reason: str = typer.Option(..., "--reason", help="why (recorded on the receipt)")):
    """Say no, before the test or after a proven test."""
    from .cli import _person_here, _unattended
    from .guard_context import WITHDRAWN

    if not _person_here() and not _unattended():
        reason = f"{WITHDRAWN}: {reason}"  # an agent takes back its fix: nobody has said no to it
    b, con, run = _env()
    run(lambda: b.referee_reject(submission_id, reason))
    _card(b, con, run, submission_id)


@referee_app.command()
def scorecard():
    """How each agent's fixes did when tested against an unchanged copy."""
    from .ui import scorecard_table

    b, con, run = _env()
    cards = run(b.referee_scorecard)
    if not cards:
        con.print("No submissions yet. Connect an agent with [accent]sniffdog referee connect <name>[/].")
        return
    con.print(scorecard_table(cards))
    con.print("[muted]score: lower bound of the proven rate (Wilson, 95%); it rises with evidence, not luck[/]")
