"""Slack: the brief, every change on an undo timer, every test that waits for a person and its verdict, in one channel.

Slack's Socket Mode carries the presses of buttons over a connection Sniffdog opens, so nothing needs a public address. Somebody
has to hold that connection: buttons are shown while `sniffdog brief --live` runs on a computer that uses the app, and otherwise
the commands to type.

* Undo and Close: anyone in the channel, because putting things back is always allowed.
* Keep, Approve and Reject: they act with the rights of whoever connected Slack, so they are for that person and for whom they
  name (`sniffdog setup --slack --approver ben`), or for ``everyone`` when somebody chose that. Settings of releases up to 0.4.1
  that never named anybody leave it to anyone in the channel, as they did; setup and doctor say so.
* A change to production itself is never approved here. The message says where: at a terminal, which shows it first.

A press counts for the change the message shows, on the cluster it was made for, and only for a minute. What came of it, who
pressed and when is written into the message and the journal. What is sent, kept for later and updated: ``slack_post``. The
tokens are in the system's keychain (`sniffdog setup --slack`), the channel and the people in HOME/slack.json.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
from pathlib import Path
from typing import Callable

from . import files

BOT, APP = "slack_bot", "slack_app"  # keychain entries
LATE = 60.0  # seconds after which a press is not carried out any more: the person has seen an error and moved on
MEMBER = re.compile(r"[UW][A-Z0-9]{6,}")
EVERYONE, NOBODY = "everyone", "nobody"  # stand among the approvers for what was chosen instead of people

MANIFEST = {
    "display_information": {"name": "Sniffdog", "description": "What broke, what changed, and safe buttons to act"},
    "features": {"bot_user": {"display_name": "sniffdog", "always_online": False}},
    "oauth_config": {"scopes": {"bot": ["chat:write", "chat:write.public"]}},
    "settings": {"interactivity": {"is_enabled": True}, "socket_mode_enabled": True,
                 "org_deploy_enabled": False, "token_rotation_enabled": False},
}


# ── settings ─────────────────────────────────────────────────────────────────

def _path() -> Path:
    from .backends import HOME

    return Path(HOME) / "slack.json"


def settings() -> dict:
    return files.read(_path())


def save_settings(channel: str, approvers: list[str], **more) -> None:
    """``more``: the channel's ID, the names of people, the workspace; what is left out stays as it was."""
    remember(channel=channel, approvers=approvers, **more)


def remember(**more) -> None:
    """Change some of the settings, and leave the rest to whoever changes it at the same moment."""
    files.change(_path(), lambda kept: {**kept, **more})


def approvers(kept: dict | None = None) -> list[str]:
    """Who may keep changes and approve tests from the channel: member IDs, or [EVERYONE] or [NOBODY] when that was chosen. Empty:
    nobody ever chose, and anyone in the channel may."""
    named = (settings() if kept is None else kept).get("approvers") or []
    return [named] if isinstance(named, str) else [str(u) for u in named]


def approve_by(who: list[str]) -> None:
    """From now on these may keep and approve too; EVERYONE or NOBODY takes the place of all who were named."""
    word = [w for w in who if w in (EVERYONE, NOBODY)][:1]
    files.change(_path(), lambda kept: {**kept, "approvers": word or [
        *dict.fromkeys([u for u in approvers(kept) if MEMBER.fullmatch(u)] + who)]})


def met(user: str, name: str) -> None:
    """Who pressed a button: the only way to learn whose name belongs to which member without asking for more permissions."""
    def with_them(kept: dict) -> dict:
        names = {u: n for u, n in (kept.get("names") or {}).items() if u != user}
        strangers = [u for u in names if u not in approvers(kept)]
        return {**kept, "names": {**{u: n for u, n in names.items() if u not in strangers[:-50]}, user: name}}

    if user and name and (settings().get("names") or {}).get(user) != name:
        files.change(_path(), with_them)


def channel() -> str:
    """Where to post: by its ID once that is known, which a renamed channel keeps."""
    s = settings()
    return s.get("channel_id") or s.get("channel") or ""


def tokens() -> tuple[str | None, str | None]:
    """The bot token and the app-level token: from the environment (a server has no keychain), else from where keys are kept."""
    from .llm import KeyStore

    store = KeyStore()
    return (os.getenv("SNIFFDOG_SLACK_BOT_TOKEN") or store.get(BOT)), (os.getenv("SNIFFDOG_SLACK_APP_TOKEN") or store.get(APP))


def configured() -> bool:
    return bool(channel() and tokens()[0])


# ── talking to Slack ─────────────────────────────────────────────────────────

def address() -> str:
    """Slack's Web API; another one for GovSlack (https://slack-gov.com/api/)."""
    return (os.getenv("SNIFFDOG_SLACK_API") or "https://slack.com/api/").rstrip("/") + "/"


def _quiet() -> logging.Logger:
    """The library's own lines would land in the middle of a screen; what matters of them is said in Sniffdog's words."""
    log = logging.getLogger("sniffdog.slack")
    if not log.handlers:
        log.addHandler(logging.NullHandler())
    log.propagate = False
    log.setLevel(logging.ERROR)
    return log


def _proxy(url: str) -> str | None:
    """The proxy this machine uses for an address, by the rules of its other programs (HTTPS_PROXY, NO_PROXY, Windows' own)."""
    from urllib.parse import urlsplit
    from urllib.request import getproxies, proxy_bypass

    from backend.harness import kube

    parts = urlsplit(url)
    host = parts.hostname or ""
    if kube.outside_the_proxy(host) or proxy_bypass(host):
        return None
    known = getproxies()
    return known.get(parts.scheme) or known.get("all") or None


def client(token: str | None = None, timeout: int = 10):
    """Slack's own client, never resending by itself: when an answer is cut off, the message may well be in the channel."""
    import ssl

    from slack_sdk import WebClient

    from .net import trusted

    trust, via = trusted(), _proxy(address())
    if (via or "").startswith("socks"):
        raise Trouble("person", f"the way to {_host()} goes through a SOCKS proxy ({_without_login(via)}), which Sniffdog can't use for Slack",
                      "Set HTTPS_PROXY to an http:// proxy")
    c = WebClient(token=token if token is not None else tokens()[0], timeout=timeout, base_url=address(), logger=_quiet(),
                  ssl=trust if isinstance(trust, ssl.SSLContext) else None, retry_handlers=[])
    c.proxy = via
    return c


class Trouble(Exception):
    """Why Slack did not take something, in words for a person. ``kind``: "later" (it did not take it), "unsure" (it may have),
    "person" (somebody has to do something first), "message" (it refuses this one message)."""

    def __init__(self, kind: str, said: str, fix: str = "", wait: float = 0.0, error: str = "") -> None:
        super().__init__(f"{said}. {fix}" if fix else f"{said}.")
        self.kind, self.said, self.fix, self.wait, self.error = kind, said, fix, wait, error


_AGAIN = "Run `sniffdog setup --slack` again"
_ADMIN = "Ask an admin of the workspace"
_WRONG = {  # what Slack answers -> what is wrong, what to do
    "invalid_auth": ("Slack does not know this token", f"{_AGAIN} with the tokens the app shows now"),
    "not_authed": ("Slack got no token", _AGAIN),
    "token_revoked": ("Slack says that the token was revoked: the app was removed, or its tokens were made anew", _AGAIN),
    "account_inactive": ("the app is no longer installed in the workspace, or whoever installed it has left", _AGAIN),
    "token_expired": ("the token has expired: this app has token rotation on, which can't be turned off again and which Sniffdog "
                      "can't follow", f"{_AGAIN} and make the app from its link, which leaves rotation off"),
    "not_allowed_token_type": ("this is another kind of token", "The bot token starts with xoxb-, the app-level token with xapp-"),
    "channel_not_found": ("Slack finds no such channel that the app may see", "Check the name. For a private channel, type "
                          "`/invite @{bot}` in it first and give its ID (channel name > About, at the very bottom)"),
    "not_in_channel": ("the app is not in that channel", "Type `/invite @{bot}` in it"),
    "is_archived": ("that channel is archived", f"{_AGAIN} and choose another one"),
    "no_permission": ("the app may not post there", "Type `/invite @{bot}` in the channel"),
    "org_login_required": ("the workspace is being moved to an organization", "Try again when that is done"),
    "ekm_access_denied": ("the workspace's own encryption keys are locked by its admins", _ADMIN),
    "team_access_not_granted": ("the app may not be used in that workspace yet", f"{_ADMIN} to approve it"),
    "enterprise_is_restricted": ("this organization does not allow the app here", _ADMIN),
    "access_denied": ("Slack denies this app access", _ADMIN), "accesslimited": ("Slack is limited on this network", _ADMIN),
    "two_factor_setup_required": ("whoever installed the app has to set up two-factor sign-in first", "Do that, then try again"),
}
_REFUSED = ("invalid_blocks", "invalid_blocks_format", "msg_blocks_too_long", "msg_too_long", "no_text", "too_many_attachments",
            "invalid_attachments", "metadata_too_large", "invalid_metadata_format", "blocks_too_long")
_SENT = ("duplicate_message_not_found", "duplicate_channel_not_found")  # the first try with the same key did arrive


def weigh(exc: BaseException) -> Trouble:
    """Any error of a call to Slack, as Trouble."""
    import http.client
    import ssl
    import urllib.error

    if isinstance(exc, Trouble):
        return exc
    answer = getattr(exc, "response", None)
    if answer is not None:
        data = getattr(answer, "data", answer)
        data = data if isinstance(data, dict) else {}
        status = getattr(answer, "status_code", None) or data.get("status") or 200
        headers = getattr(answer, "headers", None) or data.get("headers") or {}
        error = str(data.get("error") or "")
        if status == 429 or error in ("ratelimited", "rate_limited", "message_limit_exceeded"):
            try:
                wait = float(headers.get("Retry-After") or headers.get("retry-after") or 30)
            except (TypeError, ValueError):
                wait = 30.0
            return Trouble("later", "Slack is taking no more messages for a moment", wait=max(1.0, wait), error="ratelimited")
        if status == 503 or error == "service_unavailable":
            return Trouble("later", "Slack is down for a moment", wait=15, error=error)
        if status >= 500 or error in ("fatal_error", "internal_error", "request_timeout"):
            return Trouble("unsure", "Slack had a problem of its own", wait=10, error=error or str(status))
        if error in _SENT:
            return Trouble("message", "Slack has this message already", error=error)
        if error == "missing_scope":
            needs = str(data.get("needed") or "a permission")
            where = "Basic Information > App-Level Tokens" if needs.startswith("connections") else "OAuth & Permissions > Scopes"
            then = "make a new token with it there" if needs.startswith("connections") else "add it there, then install the app again"
            return Trouble("person", f"the app lacks the permission {needs}", f"In the app's settings, {where}: {then}", error=error)
        if error in _REFUSED:
            return Trouble("message", f"Slack refuses the form of this message ({error})", error=error)
        if error.startswith("restricted_action"):
            return Trouble("person", "a rule of the workspace keeps apps from posting in that channel", f"{_ADMIN}, or choose "
                           "another channel with `sniffdog setup --slack`", error=error)
        said, fix = _WRONG.get(error, (f"Slack answered: {error or 'no'}", ""))
        return Trouble("person", said, fix.replace("{bot}", settings().get("bot") or "sniffdog"), error=error)
    if isinstance(exc, urllib.error.URLError):  # it never got there
        reason = exc.reason if isinstance(exc.reason, BaseException) else exc
        host, via = _host(), _proxy(address())
        by = f" through the proxy {_without_login(via)}" if via else ""
        if isinstance(reason, ssl.SSLCertVerificationError):
            return Trouble("later", f"the certificate shown for {host}{by} is not one this computer trusts",
                           "Behind a company proxy, set SSL_CERT_FILE to the company's certificate", 60, "certificate")
        if isinstance(reason, socket.gaierror):
            return Trouble("later", f"this computer can't find {host}: no internet, or no name server that answers", wait=15, error="name")
        if "Tunnel connection failed" in str(reason) or "407" in str(reason):
            return Trouble("later", f"the proxy {_without_login(via)} does not let this through "
                           f"({str(reason).split('failed: ')[-1][:60]})", "Check HTTPS_PROXY", 60, "proxy")
        return Trouble("later", f"{host} can't be reached{by} ({_first(reason)})", wait=15, error="unreachable")
    if isinstance(exc, (TimeoutError, ConnectionError, http.client.HTTPException, ssl.SSLError)):
        return Trouble("unsure", "Slack did not answer", wait=10, error="no answer")
    return Trouble("later", f"{type(exc).__name__}: {_first(exc)}", wait=30, error=type(exc).__name__)


def _host() -> str:
    from urllib.parse import urlsplit

    return urlsplit(address()).hostname or "slack.com"


def _without_login(url: str | None) -> str:
    return re.sub(r"//[^/@]*@", "//", url or "")


def _first(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0][:120]


_ahead = 0.0  # seconds by which Slack's clock is ahead of this computer's


def ask(method: str, *, token: str | None = None, timeout: int = 10, **params) -> dict:
    """One call to Slack; raises Trouble."""
    global _ahead
    from email.utils import parsedate_to_datetime

    try:
        answer = getattr(client(token, timeout), method.replace(".", "_"))(**params)
    except Exception as exc:  # noqa: BLE001
        raise weigh(exc) from None
    try:
        _ahead = parsedate_to_datetime(answer.headers["Date"]).timestamp() - time.time()
    except (KeyError, TypeError, ValueError):
        pass
    return answer.data


def slack_time() -> float:
    """Now, by Slack's clock: this computer's may be minutes off."""
    return time.time() + _ahead


# ── text ─────────────────────────────────────────────────────────────────────

def _esc(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean(text, most: int = 160) -> str:
    """Text from a cluster, as a channel may show it: anything that looks like a credential masked first, then cut, then escaped,
    so that a log line can neither call everyone in the channel nor break the message."""
    from .blackbox import masked

    said = " ".join(masked(str(text or ""), most + 40).split())
    return _esc(said if len(said) <= most else said[:most - 1].rstrip() + "…")


def code(text, most: int = 160) -> str:
    return "`" + clean(str(text).replace("`", "'"), most) + "`"


def when(at: float, day: bool = False) -> str:
    """A time each reader sees in their own time zone."""
    return f"<!date^{int(at)}^{'{date_short_pretty} at {time}' if day else '{time}'}|{time.strftime('%H:%M', time.gmtime(at))} UTC>"


def _section(lines, block_id: str = "") -> dict:
    """Lines as one block, left whole: when they don't all fit, the last ones are left out and that is said."""
    lines = [lines] if isinstance(lines, str) else list(lines)
    out, size = [], 0
    for i, line in enumerate(lines):
        line = re.sub(r"&\w{0,4}$", "", line[:2800]) if len(line) > 2800 else line
        if size + len(line) > 2800:
            out.append(f"_and {len(lines) - i} more lines_")
            break
        out.append(line)
        size += len(line) + 1
    return {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(out) or "-"}, **({"block_id": block_id} if block_id else {})}


def _logs(lines: list[str]) -> dict:
    """The last lines of a log that fit, whole."""
    kept = [clean(str(x).replace("```", "'''"), 180) for x in lines]
    while len(kept) > 1 and sum(map(len, kept)) > 2600:
        kept.pop(0)
    return _section("```" + "\n".join(kept) + "```")


def _context(text: str, block_id: str = "") -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}], **({"block_id": block_id} if block_id else {})}


def _buttons(ref: str, origin: dict, *items: tuple[str, str, str | None]) -> dict:
    """(label, what it does, style: primary | danger | None)."""
    out = []
    for label, action, style in items:
        b = {"type": "button", "text": {"type": "plain_text", "text": label}, "action_id": f"{action}:{ref}"[:255],
             "value": json.dumps(origin, separators=(",", ":"))[:2000]}
        if style:
            b["style"] = style
        out.append(b)
    return {"type": "actions", "block_id": f"{ref}|do", "elements": out}


# ── what somebody can act on ─────────────────────────────────────────────────

def who_decides() -> str:
    """Who may keep and approve, as a message names them: without an @, which would call them every time."""
    named, known = approvers(), settings().get("names") or {}
    if not named or EVERYONE in named:
        return "anyone here"
    if named == [NOBODY]:
        return "nobody yet"
    names = [_esc(known[u]) for u in named if known.get(u)][:4]
    if more := len(named) - len(names):
        names.append(f"{more} more" if names else f"{more} named {'person' if more == 1 else 'people'}")
    return ", ".join(names)


def _with_deciders(origin: dict | None) -> dict:
    """What a button for a decision carries: where it comes from, and who may press it there, as another computer may get the press."""
    named = approvers()
    return {**(origin or {}), **({"a": named} if 0 < len(named) <= 100 else {})}


def here() -> dict:
    """Which computer and cluster a message comes from: with several computers on one app, a press may arrive at another."""
    from backend.harness import kube

    from . import slack_post

    return {"m": slack_post.machine(), "h": socket.gethostname()[:40], "c": kube.cluster_mark()}


def _did(ref: str) -> dict:
    from . import slack_post

    return slack_post.did(ref) or {}


def _by_whom(ref: str, *what: str) -> str:
    """Who pressed, when that is what became of it."""
    d = _did(ref)
    return f"by <@{d['user']}> at {when(d['at'])}" if d.get("user") and (not what or d.get("what") in what) else ""


def _plain(text: str) -> str:
    """A sentence of a screen, without its colours."""
    from rich.text import Text

    return Text.from_markup(text).plain


def _change(ref: str, data: dict, live: bool) -> tuple[list[dict], bool]:
    from backend.harness import undo as U

    from . import try_cli

    rec = U.load(ref) or data
    changes = rec.get("changes") or []
    names = [f"{rec.get('namespace') or ''}/{c.get('name')}" for c in changes] or [ref]
    title = clean(names[0], 120) + (f" and {len(names) - 1} more" if len(names) > 1 else "")
    said = [(f"{c.get('name')}: " if len(changes) > 1 else "") + str(w) for c in changes for w in c.get("words") or []]
    lines = [f"• {clean(w)}" for w in said[:6]] + ([f"_and {len(said) - 6} more: `sniffdog try`_"] if len(said) > 6 else [])
    status, deadline, at = rec.get("status") or U.ARMED, float(rec.get("deadline") or 0), when(rec.get("finished") or time.time())
    armed, state, why = status == U.ARMED, try_cli._state(rec), clean(rec.get("reason") or "", 300)
    there = re.fullmatch(r"(?:kept|undone) (by .+) in Slack", rec.get("reason") or "")  # the press reached another computer
    at = f"{clean(there[1], 90)} at {at}" if there else f"at {at}"
    end = {U.KEPT: f":white_check_mark: *Kept* {_by_whom(ref, 'kept') or at}. Nothing undoes it any more.",
           U.UNDONE: f":leftwards_arrow_with_hook: *Undone* {_by_whom(ref, 'undone') or at}.",
           U.AUTO_UNDONE: f":leftwards_arrow_with_hook: *Undone automatically* {at}: {why}",
           U.FAILED: f":x: *It could not be undone completely*: {why}. Look at it now: `sniffdog try undo {ref}`",
           U.EXPIRED: (f":leftwards_arrow_with_hook: *Undone* {at}: {why}" if rec.get("reverted", True) else
                       f":warning: *Time ran out and nothing undid it*: {why}. Undo it: `sniffdog try undo {ref}`")}.get(status, "")
    if armed and state == try_cli.OFF:  # kept, as far as anything can undo it; only the switched-off timer is still there
        armed, end = False, f":warning: *Kept* {_by_whom(ref, 'kept') or 'at a terminal'}. {clean(_plain(try_cli._notes(rec)), 400)}"
    elif armed and time.time() > deadline + 120:
        end = f":warning: Its time was up at {when(deadline)}, and it is not known yet whether it was undone: `sniffdog try`"
    elif armed:
        end = f"Undone at *{when(deadline)}* unless somebody keeps it."
        if state in (try_cli.ARMING, U.CHECKING):
            end += " Until the cluster has shown that it can do that by itself, only while the terminal stays open."
        elif state != U.PROVEN:
            short = clean((rec.get("cluster_timer") or {}).get("why_not") or "", 160)
            end += " Only while the terminal stays open" + (f" ({short})" if short else "") + "."
        if note := try_cli._notes(rec):
            end += f"\n:warning: {clean(_plain(note), 400)}"
    blocks = [_section([f"{':hourglass_flowing_sand:' if armed else ':memo:'} *{title}* was changed", *lines, end], f"{ref}|what")]
    where = " · ".join(filter(None, [clean(rec.get("context") or "", 60), f"by {clean(rec['by'], 40)}" if rec.get("by") else "", f"`{ref}`"]))
    if armed and live:
        keep = [("Keep it", "try_keep", "primary")] if approvers() != [NOBODY] else []
        blocks.append(_buttons(ref, {**_with_deciders(data.get("from")), "n": rec.get("namespace")}, *keep, ("Undo now", "try_undo", "danger")))
        where += f" · Keep: {who_decides() if keep else f'`sniffdog try keep {ref}`'} · Undo: anyone here"
    elif armed:
        where += f" · `sniffdog try keep {ref}` or `sniffdog try undo {ref}`"
    return [*blocks, _context(where, f"{ref}|who")], armed


def shown_change(contract: dict) -> tuple[list[str], str]:
    """What an approver reads of a fix, and a mark of it. Lines come back empty when a channel can't show them whole: too long,
    or with a value in them that has to stay hidden."""
    from backend.harness.masking import mask_text
    from backend.harness.wording import change_lines

    lines = change_lines(contract)
    mark = hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]
    whole = 0 < len(lines) <= 14 and all(len(x) <= 400 for x in lines) and sum(map(len, lines)) <= 1500
    return (lines if whole and all(mask_text(x) == x for x in lines) else []), mark


def direct_refusal(backend, sid: str) -> str:
    """Why a button may not approve this one: it would change production itself, and the button can't show what."""
    try:
        direct = (backend.referee_view(sid) or {}).get("on_copy") is False
    except Exception:  # noqa: BLE001 - not a test's submission: the approval itself says what is wrong
        return ""
    return (f":no_entry_sign: `{sid}` changes production itself rather than a copy, so it is approved at a terminal: "
            f"`sniffdog referee approve {sid}`") if direct else ""


def _test(ref: str, data: dict, live: bool) -> tuple[list[dict], bool]:
    from backend.harness.wording import another_version, copies_line

    from . import names
    from .backends import get_backend

    try:
        b = get_backend()
        view, contract = b.referee_view(ref), b.referee_contract(ref)
    except Exception:  # noqa: BLE001 - it is on another computer: what was known when it was sent
        return data.get("blocks") or [], bool(data.get("blocks"))
    first = (contract.get("actions") or [{}])[0]
    title = clean(names.where(first.get("namespace"), first.get("target")) or ref, 120)
    lines, mark = shown_change(contract)
    state, whom, direct = view.get("outcome"), _by_whom(ref), view.get("on_copy") is False
    said = [f"• {_esc(x.strip())}" for x in lines] or ["_The change is too long, or has a value in it that stays hidden, to be shown here._"]
    foot = f"proposed by {clean(str(view.get('agent') or data.get('agent') or 'an agent').removeprefix('agent:'), 40)} · `{ref}`"
    if state == "awaiting_approval":
        look = f"`sniffdog referee approve {ref}`"
        how = (f"*It changes production itself*, not a copy. It is approved at a terminal, which shows it first: {look}" if direct else
               f"It is {clean(copies_line(view.get('copies')), 400)}. The copies are removed when the test ends. The deployment itself is not "
               "changed." if lines else f"Look at it at a terminal: {look}")
        other = clean(another_version(contract), 300) if not direct else ""
        blocks = [_section([f":raised_hand: *{title}*: a test waits for a person", *said, how, *([f":warning: {other}"] if other else [])], f"{ref}|what")]
        begun = _did(ref).get("what") == "approving"
        if live and not begun and approvers() != [NOBODY]:
            approve = [("Approve test", "referee_approve", "primary")] if lines and not direct else []
            blocks.append(_buttons(ref, {**_with_deciders(data.get("from")), "d": mark}, *approve, ("Reject", "referee_reject", "danger")))
            foot += f" · {'Approve and reject' if approve else 'Reject'}: {who_decides()}"
        elif begun:
            blocks[0] = _section([f":test_tube: *{title}*: approved {whom}, the test is starting", *said], f"{ref}|what")
        elif not direct and lines:
            foot += f" · {look}"
        return [*blocks, _context(foot, f"{ref}|who")], True
    if state == "running":
        end = f":test_tube: *{title}*: the test is running" + (f", approved {whom}" if whom else "")
    elif state == "rejected":
        end = f":no_entry: *{title}*: rejected {whom}".rstrip()
    else:
        mark_ = {"proven": ":white_check_mark:", "improved": ":white_check_mark:", "made things worse": ":x:"}.get(view.get("words") or "", ":memo:")
        end = f"{mark_} *{title}*: {clean(view.get('words') or state or '?', 60)}"
        said.append(clean(view.get("sentence") or "", 600))
    return [_section([end, *filter(None, said)], f"{ref}|what"), _context(foot, f"{ref}|who")], state == "running"


def _sandbox(ref: str, data: dict, live: bool) -> tuple[list[dict], bool]:
    from backend.harness import sandboxes as S

    rec = S.load(ref)
    src = (rec or data).get("source") or {}
    what = clean(f"{src.get('namespace')}/{src.get('deployment')}", 120)
    if rec is None or rec.get("status") in ("closed", "down"):
        return [_context(f":broom: the sandbox of {what} is closed {_by_whom(ref)}".rstrip(), f"{ref}|what")], False
    if _did(ref).get("what") == "closing":
        return [_context(f":broom: the sandbox of {what} is being closed, {_by_whom(ref)}", f"{ref}|what")], True
    line = _section(f":package: *A sandbox is open*: a copy of {what}" + ("" if live else f" · `sniffdog sandbox down {ref}`"), f"{ref}|what")
    return [line] + ([_buttons(ref, data.get("from") or {}, ("Close it", "sandbox_down", None))] if live else []), True


ITEMS = {"change": _change, "test": _test, "sandbox": _sandbox}


def item(kind: str, ref: str, data: dict, live: bool) -> tuple[list[dict], bool]:
    """The blocks of one thing somebody can act on, as it is now, and whether it is still open."""
    return ITEMS[kind](ref, data, live)


# ── buttons ──────────────────────────────────────────────────────────────────

class NotDone(Exception):
    """Said to the person who pressed, and to nobody else. The message keeps its buttons."""


def allowed(action: str, user: str, ref: str = "", origin: dict | None = None) -> bool:
    """Undo and Close: anyone. Keep and the referee: who was named for it."""
    return not refusal(action, user, "", ref, origin)


def refusal(action: str, user: str, name: str = "", ref: str = "", origin: dict | None = None) -> str:
    """Why this person may not decide this, for them to read; empty when they may.

    The computer a message comes from has named who may, and the message says who. Another one that the press reached asks its own
    list too, because it acts with the rights of its own person. Only for keeping a change made elsewhere the first list is enough:
    it stops what that computer had set up itself."""
    from backend.harness import undo as U

    from . import slack_post

    def may(named: list) -> bool:
        return not named or EVERYONE in named or user in named

    def only(named: list) -> str:
        people = [f"<@{u}>" if MEMBER.fullmatch(str(u)) else _esc(u) for u in named[:12]] + ([f"{len(named) - 12} more"] if len(named) > 12 else [])
        return "nobody" if named == [NOBODY] else "only " + " and ".join(filter(None, [", ".join(people[:-1]), people[-1]]))

    if action in ("try_undo", "sandbox_down"):
        return ""
    origin, keep = origin or {}, action == "try_keep"
    from_another = origin.get("m") not in (None, slack_post.machine())
    ours, theirs = approvers(), origin["a"] if from_another and isinstance(origin.get("a"), list) else []
    if may(theirs) and (may(ours) or theirs and keep and U.load(ref) is None):
        return ""
    here, there = clean(socket.gethostname(), 40), clean(origin.get("h") or "the computer it comes from", 40)
    does = "keep changes" if keep else "approve and reject tests"
    if theirs and may(theirs):
        return (f"Your press reached {here}, where {only(ours)} can {does}. Nothing was done. Press again: Slack picks one of the computers "
                f"that listen. Or on {there}: `sniffdog {'try keep' if keep else 'referee approve'} {ref}`")
    who, where = (only(ours), here) if may(theirs) else (only(theirs), there)
    you = name if re.fullmatch(r"[\w.-]{1,80}", name) else user
    return (f"{who[0].upper()}{who[1:]} can {does} from Slack. Nothing was done." + (" Undo is open to everyone." if keep else "")
            + f"\nTo add you, on {where}: `sniffdog setup --slack --approver {you}`")


def _clients_for(rec: dict):
    """The cluster a change was made on; None when its context name means another one here."""
    from . import try_cli

    clients = try_cli.CLIENTS(rec.get("context") or None)
    return clients if try_cli._is_its_cluster(rec, clients) else None


def act(action: str, ref: str, user_id: str, user_name: str, origin: dict | None = None) -> str:
    """Carry out one button. Returns what became of it, for everyone; raises NotDone with what only the person who pressed hears."""
    from . import slack_post

    if action.startswith("setup"):  # a `sniffdog setup` waits for this press, and Slack gave it to this connection
        if (origin or {}).get("m") == slack_post.machine():
            slack_post.hand_on(ref, action.removeprefix("setup"), user_id, user_name)
            raise NotDone("Handed on to the terminal that waits for it.")
        raise NotDone(f"Your press reached {clean(socket.gethostname(), 40)}, and not the computer that is being connected. If its terminal still "
                      "waits, press the number again.")
    does = {"try_keep": _keep, "try_undo": _undo, "referee_approve": _approve, "referee_reject": _reject, "sandbox_down": _close}.get(action)
    if does is None:
        raise NotDone("This button comes from another version of Sniffdog. Nothing was done.")
    if not allowed(action, user_id, ref, origin):
        raise NotDone(refusal(action, user_id, user_name, ref, origin))
    first = slack_post.claim(ref, user_name or user_id)
    if first:
        raise NotDone(f"{first} pressed a moment before you, and that is being done now.")
    try:
        return does(ref, user_id, f"{user_name or user_id} in Slack", origin or {})
    finally:
        slack_post.release(ref)


def _armed(ref: str) -> dict:
    from backend.harness import undo as U

    from .try_cli import _outcome_words

    rec = U.load(ref)
    if rec is not None and rec.get("status") != U.ARMED:
        raise NotDone(f"`{ref}` is not on its undo timer any more: {_outcome_words(rec)}. Nothing was done.")
    return rec


def _its_cluster(rec: dict):
    clients = _clients_for(rec)
    if clients is None:
        raise NotDone(f"`{rec['id']}` was made on another cluster that is also called {clean(rec.get('context'), 60)}. Nothing was done: "
                      "choose that cluster with `sniffdog connect` on the computer that listens here.")
    return clients


def _keep(ref: str, user: str, by: str, origin: dict) -> str:
    from backend.harness import undo as U

    from . import slack_post, try_cli

    rec = _armed(ref)
    if rec is None:
        return _from_elsewhere("keep", ref, user, by, origin)
    clients = _its_cluster(rec)
    slack_post.note(ref, "kept", user, by)
    how, words, more = try_cli.keep_change(rec, clients, by)
    said = clean(f"{words[0].upper()}{words[1:]}".rstrip(".") + "." + "".join(f" {line[0].upper()}{line[1:]}." for line in more), 500)
    if how in (U.KEPT, "off"):
        slack_post.changed(ref)
        return f"{':white_check_mark:' if how == U.KEPT else ':warning:'} `{ref}` kept by <@{user}>. {said}"
    slack_post.forget(ref)
    raise NotDone(f"`{ref}` could not be kept{': too late' if how == 'late' else ''}. {said}")


def _undo(ref: str, user: str, by: str, origin: dict) -> str:
    from backend.harness import undo as U

    from . import slack_post, try_cli

    rec = _armed(ref)
    if rec is None:
        return _from_elsewhere("undo", ref, user, by, origin)
    clients = _its_cluster(rec)
    changes = [U.Change.from_dict(c) for c in rec.get("changes") or []]
    if moved := try_cli.changed_since(rec, changes, clients):
        raise NotDone(f"{clean(', '.join(moved))} changed again after `{ref}`, and undoing would throw that away too. If that is what you "
                      f"want, at a terminal: `sniffdog try undo {ref} --force`")
    ok, lines = try_cli.undo_all(rec, changes, clients)
    said = clean("; ".join(lines), 400)
    if rec.pop("cluster_does_it", False):
        U.save(rec)
        raise NotDone(f"`{ref}` could not be undone from here: {said}")
    rec["reverted"] = ok
    slack_post.note(ref, "undone", user, by)
    try_cli._finish(rec, U.UNDONE if ok else U.FAILED, f"undone by {by}" if ok else "; ".join(lines))
    return f":leftwards_arrow_with_hook: `{ref}` undone by <@{user}>: {said}" if ok else f":x: `{ref}` could not be fully undone: {said}"


def _from_elsewhere(what: str, ref: str, user: str, by: str, origin: dict) -> str:
    """A change made on another computer that shares this app. Its undo timer is in the cluster, so it can be kept or undone from
    here too, when this computer knows that cluster. The other computer reads there who did it, and ends the change in its record."""
    from backend.harness import kube
    from backend.harness import undo as U

    from . import slack_post, try_cli

    there, ns = clean(origin.get("h") or "another computer", 40), origin.get("n") or ""
    again = (f"`{ref}` was made on {there}, and your press reached {clean(socket.gethostname(), 40)}, which can't act on it. Press again: "
             f"Slack picks one of the computers that listen. Or on {there}: `sniffdog try {what} {ref}`")
    mark = origin.get("c") or ""
    if not ns or not mark.startswith("ca:"):
        raise NotDone(again)
    configs = (os.getenv("KUBECONFIG") or kube.default_file()).split(os.pathsep)
    context = next((c for c in [None, *[c for f in configs for c in kube.contexts_in(f)]] if kube.cluster_mark(c) == mark), "-")
    if context == "-":
        raise NotDone(again)
    clients = try_cli.CLIENTS(context)
    why = (U.keep_from_elsewhere if what == "keep" else U.undo_from_elsewhere)(clients, ns, ref, by)
    if why == "its undo timer is not in the cluster":
        raise NotDone(f"`{ref}` has no undo timer in the cluster (any more): it is over, or only the terminal on {there} can still undo it. "
                      f"`sniffdog try` there shows how it is.")
    if why:
        raise NotDone(f"`{ref}` is *not {'kept' if what == 'keep' else 'undone'}*: {clean(why, 300)}. On {there}: `sniffdog try {what} {ref}`")
    slack_post.note(ref, "kept" if what == "keep" else "undone", user, by)
    return (f":white_check_mark: *Kept* by <@{user}> at {when(time.time())}. Its undo timer is switched off; {there}, where it was made, takes it "
            "away." if what == "keep" else
            f":leftwards_arrow_with_hook: *Undone* by <@{user}> at {when(time.time())}: the cluster ran the undo that was waiting for its time.")


def _submission(ref: str, origin: dict):
    from .backends import get_backend

    b = get_backend()
    try:
        return b, b.referee_view(ref)
    except Exception:  # noqa: BLE001 - this computer does not have it
        there = clean(origin.get("h") or "the computer it was proposed on", 40)
        raise NotDone(f"The test `{ref}` waits on {there}, and your press reached {clean(socket.gethostname(), 40)}. Press again: Slack "
                      f"picks one of the computers that listen. Or on {there}: `sniffdog referee approve {ref}`") from None


def _approve(ref: str, user: str, by: str, origin: dict) -> str:
    from . import ask_person, slack_post

    b, view = _submission(ref, origin)
    if view.get("outcome") != "awaiting_approval":
        raise NotDone(f"`{ref}` does not wait for an approval any more: {clean(view.get('words') or view.get('outcome'))}. Nothing was started.")
    if refusal := direct_refusal(b, ref):
        raise NotDone(refusal)
    if why := getattr(b, "wrong_cluster", lambda sid: "")(ref):
        raise NotDone(f"Not started: {clean(why, 400)}.")
    lines, mark = shown_change(b.referee_contract(ref))
    if not lines or origin.get("d") not in (None, mark):
        raise NotDone(f"This message does not show the whole change, so it is not approved here. At a terminal: `sniffdog referee approve {ref}`")
    slack_post.note(ref, "approving", user, by)
    slack_post.refresh(ref)
    started = ask_person.start(b, ref, by=by)
    if not started["started"]:
        slack_post.forget(ref)
        raise NotDone(f"The test of `{ref}` did not start: {clean(started['detail'], 300)}. It still waits.")
    slack_post.note(ref, "approved", user, by)
    return f":test_tube: `{ref}` approved by <@{user}> at {when(time.time())}. The test runs on copies; your deployment is not changed."


def _reject(ref: str, user: str, by: str, origin: dict) -> str:
    from backend.harness import journal

    from . import slack_post

    b, view = _submission(ref, origin)
    if view.get("outcome") != "awaiting_approval":
        raise NotDone(f"`{ref}` does not wait for an approval any more: {clean(view.get('words') or view.get('outcome'))}. Nothing was done.")
    slack_post.note(ref, "rejected", user, by)
    b.referee_reject(ref, f"rejected by {by}", by=by)
    journal.write("referee.reject", f"rejected by {by}", ref=ref)
    return f":no_entry: `{ref}` rejected by <@{user}>."


def _close(ref: str, user: str, by: str, origin: dict) -> str:
    from backend.harness import sandboxes as S

    from . import sandbox_cli, slack_post

    rec = S.load(ref)
    if rec is None:
        raise NotDone(f"The sandbox `{ref}` is closed already" + (f", or it is on {clean(origin['h'], 40)}." if origin.get("h") else "."))
    slack_post.note(ref, "closing", user, by)
    slack_post.refresh(ref)
    if left := [line for line in sandbox_cli.teardown(rec) if line.startswith("could not")]:
        slack_post.forget(ref)
        raise NotDone(f"The sandbox `{ref}` is not closed: {clean(left[0], 300)}")
    slack_post.note(ref, "closed", user, by)
    return f":broom: sandbox `{ref}` closed by <@{user}>."


OUTSIDE = "This channel is shared with another company, and only people of the workspace that runs Sniffdog can press this."


def outsider(payload: dict) -> bool:
    """Whether somebody of another company pressed, in a channel that is shared with it."""
    team = (payload.get("team") or {}).get("id")
    return bool(team) and (payload.get("user") or {}).get("team_id") not in (None, team)


def press(payload: dict) -> list[tuple[str, str, bool]]:
    """What came of the buttons somebody pressed: (which thing, the words, whether everyone hears them)."""
    from . import slack_post

    out = []
    user = payload.get("user") or {}
    uid, name = user.get("id") or "", user.get("username") or user.get("name") or ""
    for a in payload.get("actions") or []:
        action, _, ref = str(a.get("action_id") or "").partition(":")
        try:
            origin = json.loads(a.get("value") or "")
        except ValueError:
            origin = {}
        try:
            if outsider(payload) and uid not in approvers():
                raise NotDone(OUTSIDE)
            with contextlib.suppress(OSError):  # a server's settings may be read-only
                met(uid, name)
            late = slack_time() - float(a.get("action_ts") or slack_time())
            if late > LATE:
                raise NotDone(f"You pressed this {max(1, round(late / 60))} minutes ago, and it arrived only now (the computer that listens was asleep "
                              "or offline). Nothing was done: look again, and press if you still want it.")
            out.append((ref, act(action, ref, uid, name, origin if isinstance(origin, dict) else {}), True))
        except NotDone as no:
            out.append((ref, str(no), False))
        except Exception as exc:  # noqa: BLE001 - a failed action is said to whoever asked for it, and never ends the recorder
            slack_post.forget(ref, only_begun=True)
            out.append((ref, f"That did not work: {clean(_words_of(exc), 300)}. Nothing is confirmed; `sniffdog try` and "
                             "`sniffdog fixes` show how things are.", False))
    return out


def _words_of(exc: BaseException) -> str:
    from backend.harness import kube

    try:
        problem, fix = kube.explain(exc, context=kube.current_context())
        return f"{problem} {fix}".strip()
    except Exception:  # noqa: BLE001
        return f"{type(exc).__name__}: {_first(exc)}"


def spoken(said: str) -> str:
    """What the channel reads, for a terminal: names instead of mentions, and the time written out."""
    names = settings().get("names") or {}
    said = re.sub(r"<@(\w+)>", lambda m: f"@{names[m[1]]}" if names.get(m[1]) else "someone", said)
    return re.sub(r"<!date\^[^|]*\|([^>]*)>", r"\1", said)


def swapped(blocks: list[dict], ref: str, said: str) -> list[dict]:
    """A message this computer did not send: the buttons of one thing give way to what became of it."""
    def of_it(b: dict) -> bool:
        return b.get("block_id") == f"{ref}|do" or any(str(e.get("action_id") or "").endswith(f":{ref}")
                                                       for e in b.get("elements") or [] if isinstance(e, dict))
    out = []
    for b in blocks:
        if of_it(b):
            out.append(_context(said, f"{ref}|done"))
        elif b.get("block_id") == f"{ref}|what":  # what was going to happen is no longer true
            text = re.sub(r"\n(?:Undone at \*|It is tested on )[^\n]*", "", (b.get("text") or {}).get("text") or "-")
            out.append({**b, "text": {"type": "mrkdwn", "text": text.replace(":hourglass_flowing_sand:", ":memo:")}})
        elif b.get("block_id") != f"{ref}|who":
            out.append({k: v for k, v in b.items() if k != "block_id" or not str(v).startswith(f"{ref}|done")})
    return out


class Listener:
    """Holds the connection over which presses arrive, for as long as the program runs. Slack ends it every few hours, laptops
    sleep, networks go: it is opened again, and when that needs a person, it says so once."""

    def __init__(self, on_note: Callable[[str], None] | None = None) -> None:
        self.on_note = on_note or (lambda m: None)
        self.client = None
        self.connected = False
        self.why = ""  # why the buttons are off
        self._stop, self._thread, self._seen = threading.Event(), None, []
        self._off, self._hello, self._greeted, self._words = "", threading.Event(), False, 0

    def start(self) -> bool:
        if not all(tokens()):
            return False
        self._thread = threading.Thread(target=self._hold, daemon=True, name="slack-listener")
        self._thread.start()
        return True

    def _hold(self) -> None:
        from . import slack_post

        wait = 2.0
        while not self._stop.is_set():
            try:
                self._open()
                if self.why or not self._greeted:
                    self.on_note("buttons work" + (" again" if self.why else " in the channel while this runs"))
                self.why, self.connected, self._greeted, wait = "", True, True, 1.0
                self._stay()
                self._shut()
            except Exception as exc:  # noqa: BLE001
                t, wait = weigh(exc), min(max(wait, 2.0) * 2, 120.0)
                if t.kind == "person":
                    slack_post.listening(0)  # nobody answers a press now: the messages say so, and only then does anybody hear of it
                if not self.why:
                    self.on_note(f"buttons are off: {t}" + ("" if t.kind == "person" else " Trying again."))
                self.why, self.connected = str(t), False
                self._shut()
                self._stop.wait(max(wait / 2, t.wait if t.error == "ratelimited" else 0, 60.0 if t.kind == "person" else 0))
        slack_post.listening(0)

    def _open(self) -> None:
        from slack_sdk.socket_mode import SocketModeClient

        bot, app = tokens()
        if not (bot and app):
            raise Trouble("person", "the tokens are no longer on this computer", _AGAIN)
        self._off, self._hello = "", threading.Event()
        ask("auth.test", token=bot)  # it also tells Slack's time, by which a late press is known
        c = SocketModeClient(app_token=app, web_client=client(bot), logger=_quiet(), auto_reconnect_enabled=False,
                             on_message_listeners=[self._heard])
        c.proxy = _proxy(address())
        c.socket_mode_request_listeners.append(self._got)
        self.client = c
        c.connect()
        if not c.is_connected() or not self._hello.wait(5):
            raise Trouble("later", "Slack did not open the connection for the buttons", wait=5)
        self._stop.wait(0.3)
        self._turned_off()

    def _turned_off(self) -> None:
        if self._off:
            raise Trouble("person", self._off, "Turn it on in the app's settings, under Socket Mode")

    def _stay(self) -> None:
        """Until the connection is lost. While Slack replaces one by the next, there is none for a moment."""
        from . import slack_post

        beat, lost, hung, words = 0.0, 0, 0, self._words
        while not self._stop.is_set() and lost < 4 and hung < 4:
            self._turned_off()
            lost = 0 if self.client.is_connected() else lost + 1
            hung, words = hung + 1 if self._readable() and self._words == words else 0, self._words
            if not lost and time.time() - beat > 10:
                beat = time.time()
                slack_post.listening(beat)
            self._stop.wait(0.3)

    def _readable(self) -> bool:
        """Whether there is something to read at this moment. When the other side has hung up there always is, and it is nothing: Slack's
        library goes on reading that on Linux, as fast as it can, until five of its heartbeats have failed."""
        import selectors

        try:
            with selectors.DefaultSelector() as s:
                s.register(self.client.current_session.sock, selectors.EVENT_READ)
                return bool(s.select(0))
        except (AttributeError, OSError, TypeError, ValueError):  # it is closed: ``is_connected`` says so
            return False

    def _heard(self, raw: str) -> None:
        self._words += 1
        if '"link_disabled"' in raw:
            self._off = "Socket Mode, which carries the presses, is turned off for this app"
        self._hello.set()

    def _shut(self, patience: float = 0.0) -> None:
        c, self.client = self.client, None
        if c is None:
            return

        def close() -> None:  # next to it: it takes seconds, and the new connection is waited for
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass

        t = threading.Thread(target=close, daemon=True, name="slack-close")
        t.start()
        t.join(patience)

    def _got(self, c, req) -> None:
        from slack_sdk.socket_mode.response import SocketModeResponse

        if req.envelope_id in self._seen:
            return
        self._seen = [*self._seen[-200:], req.envelope_id]
        try:
            c.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        except Exception:  # noqa: BLE001 - whoever pressed sees an error in Slack, so nothing may happen behind it
            return
        if req.type == "interactive" and (req.payload or {}).get("type") == "block_actions":
            threading.Thread(target=self._run, args=(req.payload,), daemon=True).start()

    def _run(self, payload: dict) -> None:
        from . import slack_post

        who = (payload.get("user") or {}).get("username") or "somebody"
        for ref, said, everyone in press(payload):
            self.on_note(spoken(said if everyone else f"{who} was told: {said.splitlines()[0]}"))
            try:
                if everyone:
                    slack_post.answered(payload, ref, said)
                else:
                    slack_post.whisper(payload, said)
                    slack_post.refresh(ref)  # the message may have been behind
            except Exception:  # noqa: BLE001 - what was done is done and in the journal
                pass

    def stop(self) -> None:
        self._stop.set()
        self._shut(3)  # for good: Slack would hand a press to a connection that is open and has nobody behind it
        if self._thread is not None:
            self._thread.join(3)


# ── kept for whoever calls them ──────────────────────────────────────────────

def post_change(record: dict) -> None:
    """`try` armed a change: say so in the channel. Never fails or holds up the command."""
    from . import slack_post

    slack_post.change(record)
