"""`sniffdog setup --slack`, for somebody who has never made a Slack app: one link, two tokens, a channel, and a press to prove it.

Every answer is checked against Slack as it is given, and what is wrong is said with the one thing to do about it. A token that is
pasted in the other's place is recognised. Tokens are typed unseen, kept in the system's keychain, and never printed.

Whoever presses is the first who may keep changes and approve tests from the channel. Everybody there can reach the buttons, so the
press is asked for by a number that only the terminal shows. ``--approver`` adds others, or opens it to everyone.
"""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import threading
import time
import urllib.parse

import typer
from rich.markup import escape

from . import slack
from .slack import Trouble

NEW_APP = "https://api.slack.com/apps?new_app=1&manifest_json="
TRIES = 4
PATIENCE = 120.0  # seconds in which the press has to come
ADD = "sniffdog setup --slack --approver"  # and a name without its @, which PowerShell would swallow

_OTHER = (  # what somebody may paste instead, and what it is
    (re.compile(r"xoxe[.-]"), "This is a token of an app that changes its tokens by itself, which Sniffdog can't follow. That can't be "
                                         "turned off again: make a new app from the link above, which leaves it off."),
    (re.compile(r"xoxp-"), "This is a user token, which acts as you. The bot token is on the same page and starts with xoxb-."),
    (re.compile(r"xoxa-|xoxs-|xoxc-|xoxd-"), "This is a token of another kind. The bot token starts with xoxb-."),
    (re.compile(r"https?://hooks\."), "This is a webhook, which can post but carries no buttons. With a webhook alone: sniffdog brief --slack <address>."),
    (re.compile(r"[0-9a-f]{32}$"), "This looks like the app's signing or client secret. Sniffdog does not need it."),
)


def link() -> str:
    return NEW_APP + urllib.parse.quote(json.dumps(slack.MANIFEST, separators=(",", ":")))


def _kind(token: str) -> str:
    return "bot" if token.startswith("xoxb-") else "app" if token.startswith("xapp-") else ""


def what_is_it(text: str) -> str:
    """What was pasted instead of a token, in a sentence that does not repeat it."""
    for shape, said in _OTHER:
        if shape.match(text):
            return said
    return "This is not a token of a Slack app: those start with xoxb- and xapp-." if text else "Nothing was entered."


def app_id(app_token: str) -> str:
    """The app an app-level token belongs to is part of it: xapp-1-A0123...-..."""
    m = re.match(r"xapp-\d+-(A[A-Z0-9]+)-", app_token)
    return m[1] if m else ""


def channel_of(text: str) -> str:
    """A channel as Slack takes it, from its name, its ID, or a copied link."""
    text = text.strip()
    if m := re.search(r"/(?:archives|messages)/([CGD][A-Z0-9]{6,})", text):
        return m[1]
    return text if re.fullmatch(r"[CG][A-Z0-9]{8,}", text) else "#" + text.lstrip("#").strip().lower().replace(" ", "-") if text.strip("# ") else ""


def meant(typed: list[str]) -> list[str]:
    """Whom ``--approver`` names: member IDs, "me", or the word for everyone or nobody. Raises Trouble when that is not clear."""
    names, out = slack.settings().get("names") or {}, []
    for w in filter(None, re.split(r"[\s,;]+", " ".join(typed))):
        name, tagged = w.lstrip("@").lower(), re.fullmatch(r"<@([UW][A-Z0-9]{6,})(?:\|[^>]*)?>", w)
        theirs = [u for u, n in names.items() if str(n).lower() == name]
        if tagged or slack.MEMBER.fullmatch(w):
            out.append(tagged[1] if tagged else w)
        elif w.lower() in ("me", slack.NOBODY) or name == slack.EVERYONE:  # (Slack gives nobody the name "everyone")
            out.append(name)
        elif len(theirs) == 1:
            out.append(theirs[0])
        else:
            known = ", ".join(sorted(names.values())[:12])
            raise Trouble("person", f"Sniffdog does not know which member {name[:40] or w[:40]} is",
                          "Give the member ID (in Slack: their profile > ⋮ > Copy member ID), or have them press a button in "
                          f"{slack.settings().get('channel') or 'the channel'} first" + (f". Known by name so far: {known}" if known else ""))
    if typed and not out:
        raise Trouble("person", "--approver needs a name", "Nothing was changed")
    if len(out) > 1 and {slack.EVERYONE, slack.NOBODY} & set(out):
        raise Trouble("person", "everyone and nobody can't be given together with a name", "Nothing was changed")
    return out


def check_bot(token: str) -> dict:
    """Ask Slack about a bot token. Raises Trouble when it is no good, or lacks a permission."""
    said = slack.ask("auth.test", token=token)
    if not said.get("bot_id"):
        raise Trouble("person", "this token acts as a person and not as the app", "Copy the Bot User OAuth Token, which starts with xoxb-")
    return said


def check_app(token: str) -> None:
    """Ask Slack for a connection with an app-level token, without opening it."""
    try:
        slack.client("-").apps_connections_open(app_token=token)
    except Exception as exc:  # noqa: BLE001
        raise slack.weigh(exc) from None


def run(approver: list[str] | None = None) -> None:
    """Connect Slack; or, when it is connected and somebody is named, only say who may keep and approve from there."""
    from . import slack_post
    from .cli import _require_person
    from .setup_cli import _console

    _require_person("naming who approves from Slack" if approver else "connecting Slack")
    con = _console()
    try:
        who = meant(approver or [])
        connected = bool(who) and slack.configured()
        me = _connect(con) if not connected else _press(con) if "me" in who else {}
        if connected and "me" in who and not me:
            raise Trouble("person", "Nobody was added, because the number was not pressed", "Run this again")
        _decide(who, me)
        _say_who(con)
    except Trouble as t:
        con.print(f"[bad]✗[/] {escape(t.said[:1].upper() + t.said[1:])}." + (f" {escape(t.fix)}." if t.fix else ""))
        raise typer.Exit(1) from None
    slack_post.try_again_now()
    waits = len(slack_post.waiting())
    slack_post.deliver(patience=2)
    slack_post.refresh(timeout=4)  # the messages with buttons say who may press them
    if waits:
        con.print(f"  [muted]{waits} {'message' if waits == 1 else 'messages'} that waited for Slack {'is' if waits == 1 else 'are'} sent now.[/]")
    if not connected:
        con.print("\n  Changes made with [accent]sniffdog try[/] and tests that wait for a person arrive there from now on."
                  "\n  [muted]The brief:[/] [accent]sniffdog brief --slack app[/]   [muted]Buttons, and deaths as they happen:[/] "
                  "[accent]sniffdog brief --live[/]\n  [muted]On a colleague's computer: this command with the same two tokens.[/]")


def _connect(con) -> dict:
    """The app, its two tokens, the channel, and the press. Returns who pressed."""
    con.print("[bold]1.[/] Open this link. It makes the app with everything filled in: choose your workspace, then [bold]Create[/].\n")
    con.print(link(), soft_wrap=True, markup=False, highlight=False)
    con.print("\n[bold]2.[/] On the app's page, [bold]Install App[/] > [bold]Install to Workspace[/] > [bold]Allow[/]."
              "\n   [muted]\"Request to install\" instead means that an admin has to approve it first: send the request, and run this again when it "
              "is approved.[/]")
    con.print("[bold]3.[/] Copy two tokens, in any order. [muted]They are not shown while you paste them.[/]")
    con.print("   [muted]Install App > Bot User OAuth Token (xoxb-...)[/]")
    con.print("   [muted]Basic Information > App-Level Tokens > Generate Token and Scopes: any name, add the scope connections:write (xapp-...)[/]\n")
    found, who = _tokens(con)
    name, where = _channel(con, found["bot"], app_id(found["app"]))
    store, before = _keep(found), slack.settings()
    more = {"channel_id": where, "team": who.get("team"), "team_id": who.get("team_id"), "bot": who.get("user"), "app_id": app_id(found["app"])}
    if before.get("channel") and before.get("team_id") in (None, who.get("team_id")):  # connected before: what was chosen stays
        was = slack.approvers()
        named = [u for u in was if u in (slack.EVERYONE, slack.NOBODY) or slack.MEMBER.fullmatch(u)] or ([slack.NOBODY] if was else [])
    else:  # until the press it is closed to all, so that a setup that ends halfway leaves nothing open
        named, more = [slack.NOBODY], {**more, "names": {}, "me": ""}
    slack.save_settings(name, named, **more)
    con.print(f"  [ok]✓[/] posting in {escape(name)} of {escape(who.get('team') or '')} as {escape(who.get('user') or '')} "
              f"[muted](the tokens are in {escape(store)})[/]")
    return _press(con, "[bold]4.[/] ")


def _tokens(con) -> tuple[dict, dict]:
    """Both tokens, whichever comes first, each checked at once."""
    found: dict[str, str] = {}
    who: dict = {}
    for _ in range(2 * TRIES):
        lacks = [k for k in ("bot", "app") if k not in found]
        if not lacks:
            break
        asked = {"bot": "Bot token (xoxb-...)", "app": "App-level token (xapp-...)"}[lacks[0]]
        token = typer.prompt(asked, hide_input=True, default="", show_default=False).strip().strip("'\"")
        kind = _kind(token)
        if not kind or re.match(r"xoxb-\d+-\d+$", token):
            con.print(f"  [bad]✗[/] {what_is_it(token)}")
            continue
        try:
            if kind == "bot":
                who = check_bot(token)
            else:
                check_app(token)
        except Trouble as t:
            if t.kind in ("later", "unsure"):
                raise
            con.print(f"  [bad]✗[/] {escape(t.said[:1].upper() + t.said[1:])}." + (f" {escape(t.fix)}." if t.fix else ""))
            continue
        if kind != lacks[0]:
            con.print(f"  [muted]That was the {'app-level' if kind == 'app' else 'bot'} token: fine, it is kept.[/]")
        found[kind] = token
        con.print("  [ok]✓[/] " + (f"the bot token works: {escape(who.get('user') or '')} in {escape(who.get('team') or '')}" if kind == "bot"
                                   else "the app-level token works"))
    if len(found) < 2:
        raise Trouble("person", "the tokens were not right", "Nothing was changed. Run `sniffdog setup --slack` again when you have both")
    return found, who


def _channel(con, bot: str, app: str) -> tuple[str, str]:
    """The channel, proven by posting in it. Returns (its name as typed, its ID)."""
    before = slack.settings().get("channel") or ""
    for _ in range(TRIES):
        name = channel_of(typer.prompt("Channel, like #oncall", default=before or None))
        if not name:
            continue
        try:
            said = slack.ask("chat.postMessage", token=bot, channel=name, unfurl_links=False,
                             text="Sniffdog is connected. The brief, every change made with `sniffdog try` and every test that waits for a person arrive here.")
        except Trouble as t:
            if t.kind in ("later", "unsure"):
                raise
            con.print(f"  [bad]✗[/] {escape(t.said[:1].upper() + t.said[1:])}." + (f" {escape(t.fix)}." if t.fix else ""))
            continue
        theirs = (said.get("message") or {}).get("app_id") or ((said.get("message") or {}).get("bot_profile") or {}).get("app_id") or ""
        if app and theirs and app != theirs:
            raise Trouble("person", "the two tokens belong to two different apps, so buttons would never answer",
                          "Take both from the same app's page, then run this again")
        return name, said["channel"]
    raise Trouble("person", "there is no channel to post in yet", "Nothing was changed. Run `sniffdog setup --slack` again")


def _keep(found: dict) -> str:
    from .llm import KeyStore

    store = KeyStore()
    store.set(slack.BOT, found["bot"])
    store.set(slack.APP, found["app"])
    where = store.where(slack.BOT) or "your home folder"
    return "your system's keychain" if where == "keychain" else where.replace("file ", "a file only you can read: ")


def _numbers() -> tuple[list[int], int]:
    """What the buttons say, and the one of them that the terminal shows."""
    these = secrets.SystemRandom().sample(range(10, 100), 5)
    return these, secrets.choice(these)


def _press(con, step: str = "") -> dict:
    """The one proof that buttons work is a press. It also tells who the person is, which nobody knows by heart. It has to be the
    person at this terminal, who may keep and approve from then on: they press the number that is shown here. Everybody has one try."""
    from . import slack_post

    if not all(slack.tokens()):
        raise Trouble("person", "buttons need the app-level token too", "Run `sniffdog setup --slack` first")
    (these, right), mine, channel = _numbers(), f"setup-{secrets.token_hex(4)}", slack.settings().get("channel") or "the channel"
    done, one, who, tried = threading.Event(), threading.Lock(), {}, set()

    def counts(uid: str, name: str, number: str) -> bool:
        with one:
            if done.is_set():
                return False
            if number == str(right) and uid and uid not in tried:
                who.update(id=uid, name=name)
                done.set()
                return True
            again = uid in tried
            tried.add(uid)
        if not again:
            con.print(f"  [change]▲[/] {escape(name or uid)} pressed {escape(number[:8])}, which does not count. [muted]If that was you: Ctrl-C, "
                      f"then [/][accent]{ADD} me[/]")
        return False

    class Once(slack.Listener):
        def _run(self, payload: dict) -> None:
            action, _, ref = str(((payload.get("actions") or [{}])[0]).get("action_id") or "").partition(":")
            if not action.startswith("setup"):
                return super()._run(payload)  # another button, which Slack handed to this connection: it is answered as always
            user, said = payload.get("user") or {}, slack.OUTSIDE if slack.outsider(payload) else ""
            if not said and not (ref == mine and counts(user.get("id") or "", user.get("username") or user.get("name") or "", action[5:])):
                said = ("This does not count: it takes the number that the terminal shows, at the first try. If you are at that terminal: "
                        f"Ctrl-C there, then `{ADD} me`")
            with contextlib.suppress(Exception):  # what counts is settled; only the answer in Slack did not get there
                if said:
                    slack_post.whisper(payload, said)

    asks = "If you are connecting Sniffdog right now: press the number that your terminal shows."
    try:
        sent = slack.ask("chat.postMessage", channel=slack.channel(), text=asks, blocks=[slack._section(asks), slack._buttons(
            mine, {"m": slack_post.machine()}, *[(str(n), f"setup{n}", None) for n in these])])
    except Trouble as t:
        con.print(f"  [change]▲[/] {escape(str(t))}")
        return {}
    listener, live = Once(), slack_post.listening()
    listener.start()
    con.print(f"{step}In {escape(channel)}, press [bold]{right}[/] now. [muted]It shows that the buttons work, and who you are. Ctrl-C skips this.[/]")
    try:
        until = time.monotonic() + PATIENCE
        while not done.wait(0.2) and time.monotonic() < until:
            for p in slack_post.handed_on(mine):  # a `brief --live` in another window here got them
                counts(p["user"], p["name"], p["what"])
            if listener.why:
                con.print(f"  [change]▲[/] {escape(listener.why)}")
                break
    except KeyboardInterrupt:
        pass
    finally:
        done.set()
        listener.stop()
        slack_post.handed_on(mine)
        if live:
            slack_post.listening(time.time())  # the other window still does
    said = f"Buttons work: <@{who['id']}> pressed the number." if who else "This is over: the number was not pressed."
    try:
        slack.ask("chat.update", channel=sent["channel"], ts=sent["ts"], text=said, blocks=[slack._section(said)])
    except Trouble:
        pass
    if who or tried:
        con.print("  [ok]✓[/] the buttons work")
    elif not listener.why:
        con.print("  [change]▲[/] No press arrived. If you did press: in the app's settings, Interactivity & Shortcuts and Socket Mode have to be on. "
                  "Messages are posted either way.")
    return who


# ── who may keep and approve ─────────────────────────────────────────────────

def _decide(who: list[str], me: dict) -> None:
    """Write down who may: whom the command names, and whoever proved the setup. Settings that never named anybody, or everyone, stay
    as they are unless the command says otherwise."""
    if me:
        slack.met(me["id"], me["name"])
        slack.remember(me=me["id"])
    chosen, named = [u for u in who if u != "me"], slack.approvers()
    if me and not {slack.EVERYONE, slack.NOBODY} & set(chosen) and (who or named and slack.EVERYONE not in named):
        chosen.insert(0, me["id"])
    if chosen:
        slack.approve_by(chosen)


def who_may() -> tuple[bool, str, str]:
    """(whether that is somebody's choice, who may approve and keep from the channel, the command that changes it)."""
    s, named = slack.settings(), slack.approvers()
    if not named:
        return False, "anyone in the channel can approve tests and keep changes, because nobody was named", (
            f"Only you: `{ADD} me`. To leave it so: `--approver everyone`")
    if slack.EVERYONE in named:
        return True, "anyone in the channel can approve tests and keep changes, as chosen", f"Only you: `{ADD} me`"
    if named == [slack.NOBODY]:
        return False, "nobody can approve tests or keep changes yet", f"You: `{ADD} me`"
    names = s.get("names") or {}
    known = {u: f"@{names[u]}" if names.get(u) else u for u in named}
    people = [f"you ({known[u]})" for u in named if u == s.get("me")] + [known[u] for u in named if u != s.get("me")]
    people = people if len(people) < 6 else [*people[:4], f"{len(people) - 4} more"]
    listed = " and ".join(filter(None, [", ".join(people[:-1]), people[-1]]))
    more = f"Add others: `{ADD} ben`, or `--approver everyone`" if s.get("me") in named else f"Add yourself: `{ADD} me`"
    return True, f"only {listed} can approve tests and keep changes", more


def _say_who(con) -> None:
    chosen, said, change = who_may()
    undo = " Undo is open to everyone." if slack.approvers() not in ([], [slack.EVERYONE]) else ""
    typed = re.sub(r"`([^`]*)`", r"[/][accent]\1[/][muted]", escape(change))
    con.print(f"  {'[ok]✓[/]' if chosen else '[change]▲[/]'} From Slack, {escape(said)}.{undo}\n    [muted]{typed}[/]")


# ── for `sniffdog doctor` ────────────────────────────────────────────────────

def health(patience: int = 4) -> tuple[bool | None, str, str]:
    """(works, what is so, what to do). None: it can't be told now."""
    from . import slack_post

    s, (bot, app) = slack.settings(), slack.tokens()
    waits = len(slack_post.waiting())
    more = f"; {waits} {'message waits' if waits == 1 else 'messages wait'} to be sent" if waits else ""
    if none := [u for u in slack.approvers() if not (slack.MEMBER.fullmatch(u) or u in (slack.EVERYONE, slack.NOBODY))]:  # taken up to 0.4.1
        return False, f"nobody can be {escape(none[0])[:40]}: that is no member ID, so keeping and approving in Slack is closed to them", (
            f"Run `{ADD} me`: it learns who you are from one press.")
    try:
        who = slack.ask("auth.test", token=bot, timeout=patience)
        if not app:
            return None, f"posting in {s.get('channel')}, without buttons{more}", "Run `sniffdog setup --slack` for the app-level token."
        slack.client("-", patience).apps_connections_open(app_token=app)
    except Exception as exc:  # noqa: BLE001
        t = slack.weigh(exc)
        if t.kind in ("later", "unsure"):
            return None, f"{t.said}{more}", f"{t.fix}." if t.fix else "What there is to say is kept and sent later."
        return False, f"{t.said}{more}", f"{t.fix}." if t.fix else ""
    chosen, may, change = who_may()
    return chosen or None, f"posting in {s.get('channel')} of {who.get('team')}; {may}{more}", "" if chosen else f"{change}."
