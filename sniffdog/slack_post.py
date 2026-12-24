"""What Sniffdog says in Slack, and keeping it true.

Every command writes its message down first (HOME/slack.sqlite3) and then sends it. What Slack does not take stays there, and the
next command that has something to say, or `sniffdog brief --live`, sends it as things are by then: a change that was undone
meanwhile says so instead of offering a button. Each message has a key of its own, which Slack knows it by when its answer was lost
and it is sent again. A message with something open in it is updated when that changes, wherever it changed.

Deaths are grouped. A container that dies every five minutes is one message that counts, and a node that takes forty workloads with
it is one list.

With several computers on one app, one of them speaks for a cluster. It keeps a notice on Slack's list of scheduled messages that
says nobody is watching any more, and puts it off every few minutes. The others see it there and stay quiet. When that computer
sleeps, loses its network or is closed without a word, one of them takes over, or Slack posts the notice.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import re
import sqlite3
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from . import slack
from .slack import Trouble, clean, when

A_DAY = 86400.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS said (
  n INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '',
  channel TEXT NOT NULL, data TEXT NOT NULL, made REAL NOT NULL, state TEXT NOT NULL DEFAULT 'waiting', after REAL NOT NULL DEFAULT 0,
  taken REAL NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0, why TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL DEFAULT '',
  shown TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS said_state ON said(state, after);
CREATE TABLE IF NOT EXISTS did (ref TEXT PRIMARY KEY, what TEXT, user TEXT, name TEXT, at REAL);
CREATE TABLE IF NOT EXISTS busy (ref TEXT PRIMARY KEY, name TEXT, since REAL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


@contextlib.contextmanager
def _db():
    """One short transaction on the file that every command of this computer shares."""
    from .backends import HOME

    path = Path(HOME) / "slack.sqlite3"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    con = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    try:
        con.row_factory = sqlite3.Row
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.close()


def _meta(con, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", [key]).fetchone()
    return json.loads(row["value"]) if row else default


def _set(con, key: str, value) -> None:
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", [key, json.dumps(value)])


def machine() -> str:
    """What tells this computer from another one that uses the same app."""
    with _db() as con:
        if not (mine := _meta(con, "machine")):
            _set(con, "machine", mine := uuid.uuid4().hex[:8])
        return mine


def listening(at: float | None = None) -> bool:
    """Whether a `brief --live` of this computer holds the connection for buttons; ``at``: it does (now), or no longer (0)."""
    with contextlib.suppress(sqlite3.Error, OSError):
        with _db() as con:
            if at is not None:
                _set(con, "listening", at)
            return time.time() - float(_meta(con, "listening", 0) or 0) < 45
    return False


# ── who did what ─────────────────────────────────────────────────────────────

def note(ref: str, what: str, user: str, name: str) -> None:
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO did (ref, what, user, name, at) VALUES (?,?,?,?,?)", [ref, what, user, name, time.time()])


def did(ref: str) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM did WHERE ref=?", [ref]).fetchone()
        return dict(row) if row else None


def forget(ref: str, only_begun: bool = False) -> None:
    with contextlib.suppress(sqlite3.Error, OSError):
        with _db() as con:
            con.execute("DELETE FROM did WHERE ref=?" + (" AND what IN ('approving', 'closing')" if only_begun else ""), [ref])


def hand_on(ref: str, number: str, user: str, name: str) -> None:
    """A press for a `sniffdog setup` that waits in another window of this computer. Each one is kept, however close they come."""
    note(f"{ref}/{uuid.uuid4().hex}", number, user, name)


def handed_on(ref: str) -> list[dict]:
    """Those presses, in their order, each once."""
    with _db() as con:
        rows = con.execute("SELECT rowid, * FROM did WHERE ref LIKE ? ORDER BY at, rowid", [f"{ref}/%"]).fetchall()
        con.executemany("DELETE FROM did WHERE ref=?", [[r["ref"]] for r in rows])
        return [dict(r) for r in rows]


def claim(ref: str, name: str) -> str:
    """Take one thing for one press. Returns who is at it already; empty when it is yours."""
    now = time.time()
    with _db() as con:
        con.execute("DELETE FROM busy WHERE since < ?", [now - 600])
        row = con.execute("SELECT name FROM busy WHERE ref=?", [ref]).fetchone()
        if row:
            return row["name"] or "Somebody"
        con.execute("INSERT INTO busy (ref, name, since) VALUES (?,?,?)", [ref, name, now])
    return ""


def release(ref: str) -> None:
    with _db() as con:
        con.execute("DELETE FROM busy WHERE ref=?", [ref])


# ── writing down, sending, updating ──────────────────────────────────────────

def _add(kind: str, ref: str, data: dict) -> int:
    now = time.time()
    with _db() as con:
        if kind in slack.ITEMS and (row := con.execute("SELECT n FROM said WHERE kind=? AND ref=?", [kind, ref]).fetchone()):
            return row["n"]
        con.execute("DELETE FROM said WHERE made < ?", [now - 14 * A_DAY])
        con.execute("DELETE FROM did WHERE at < ?", [now - 14 * A_DAY])
        return con.execute("INSERT INTO said (key, kind, ref, channel, data, made) VALUES (?,?,?,?,?,?)",
                           [str(uuid.uuid4()), kind, ref, slack.channel(), json.dumps(data), now]).lastrowid


def _rows(where: str, *values) -> list[dict]:
    with _db() as con:
        return [dict(r) for r in con.execute(f"SELECT * FROM said WHERE {where} ORDER BY n", values)]


def _change(n: int, **fields) -> None:
    with _db() as con:
        con.execute(f"UPDATE said SET {','.join(f'{k}=?' for k in fields)} WHERE n=?", [*fields.values(), n])


def _settle(row: dict, **how) -> bool:
    """Write down how a message stands after an update, unless somebody else did since ``row`` was read. Two windows may bring the same
    message up to date, and Slack may take the older text last."""
    with _db() as con:
        if con.execute(f"UPDATE said SET {','.join(f'{k}=?' for k in how)} WHERE n=? AND state='up' AND shown=?",
                       [*how.values(), row["n"], row["shown"]]).rowcount:
            return True
        now = con.execute("SELECT shown FROM said WHERE n=?", [row["n"]]).fetchone()
        return now is None or now["shown"] == how["shown"]


def _hush(until: float) -> None:
    with _db() as con:
        _set(con, "quiet_until", until)


def _take() -> dict | None:
    """The oldest message that waits, for this process alone. One that another process took a minute ago and never came back
    from is taken again: with its old key."""
    now = time.time()
    with _db() as con:
        if now < float(_meta(con, "quiet_until", 0)):
            return None
        con.execute("UPDATE said SET state='dropped', why='it waited for a day' WHERE state='waiting' AND made < ?", [now - A_DAY])
        row = con.execute("SELECT * FROM said WHERE (state='waiting' AND after<=?) OR (state='sending' AND taken<?) ORDER BY n LIMIT 1",
                          [now, now - 60]).fetchone()
        if row is None:
            return None
        con.execute("UPDATE said SET state='sending', taken=?, tries=tries+1 WHERE n=?", [now, row["n"]])
        return dict(row)


def waiting() -> list[dict]:
    """What Slack has not taken yet."""
    try:
        return _rows("state IN ('waiting', 'sending')")
    except (sqlite3.Error, OSError):
        return []


def try_again_now() -> None:
    """The way to Slack was set up anew: nothing has to wait for its next turn."""
    with _db() as con:
        con.execute("UPDATE said SET after=0, channel=? WHERE state='waiting'", [slack.channel()])
        _set(con, "quiet_until", 0)


def _words(blocks: list[dict]) -> str:
    out = [b["text"]["text"] if isinstance(b.get("text"), dict) else b.get("text") or "\n".join(
        e.get("text") or "" for e in b.get("elements") or [] if isinstance(e.get("text"), str)) for b in blocks]
    return "\n".join(filter(None, out))[:3500]


def compose(row: dict) -> tuple[str, list[dict], bool]:
    """A message as it reads now: (the line of a notification, its blocks, whether something in it is still open)."""
    data, kind = json.loads(row["data"]), row["kind"]
    own = listening()
    live = own or somebody_listens()

    def of(k: str, ref: str, d: dict) -> tuple[list[dict], bool]:
        return slack.item(k, ref, {**d, "from": d.get("from") or data.get("from")}, live if k == "change" else own)

    if kind in slack.ITEMS:
        blocks, still = of(kind, row["ref"], data)
    elif kind == "brief":
        blocks, still = list(data["top"]), False
        for k, ref, d in data["items"]:
            more, open_ = of(k, ref, d)
            blocks, still = blocks + more, still or open_
        blocks += data["rest"]
    elif kind == "deaths":
        blocks, still = deaths_blocks(data), True
    else:
        blocks, still = data.get("blocks") or [], False
    sent = float(row["ts"] or time.time())
    if sent - row["made"] > 180:
        blocks = [*blocks[:49], slack._context(f":hourglass: from {when(row['made'], day=True)}; Slack could not be reached until {when(sent)}")]
    return data["text"], blocks[:50], still


def _print(text: str, blocks: list[dict]) -> str:
    return hashlib.sha256(json.dumps([text, blocks]).encode()).hexdigest()[:24]


def _send(row: dict, timeout: int) -> Trouble | None:
    data = json.loads(row["data"])
    try:
        text, blocks, still = compose(row)
    except Exception as exc:  # noqa: BLE001 - a thing that can't be read any more: what was known of it
        text, blocks, still = data["text"], [slack._context(f"details can't be shown ({type(exc).__name__})")], False
    plain = bool(data.get("plain"))
    try:
        got = slack.ask("chat.postMessage", timeout=timeout, channel=row["channel"], text=(_words(blocks) or text) if plain else text,
                        blocks=None if plain else blocks or None, client_msg_id=row["key"], unfurl_links=False, unfurl_media=False)
    except Trouble as t:
        now = time.time()
        if t.error in slack._SENT:
            _change(row["n"], state="closed", why="sent before")
            return None
        if t.kind == "message":  # its form is refused: the same words without the form, and if that is refused too, no more
            _change(row["n"], **({"state": "dropped", "why": str(t)} if plain else
                                 {"state": "waiting", "after": 0, "data": json.dumps({**data, "plain": True})}))
            return t if plain else None
        if t.error == "ratelimited":
            _hush(now + t.wait)
        pause = 600 if t.kind == "person" else t.wait if t.error == "ratelimited" else min(300.0, max(t.wait, 5 * 2 ** row["tries"]))
        _change(row["n"], state="waiting", after=now + pause, why=str(t))
        return t
    _change(row["n"], ts=got["ts"], channel=got.get("channel") or row["channel"], shown="" if plain else _print(text, blocks), why="",
            state="up" if still and not plain else "closed", after=time.time() + (15 if row["kind"] == "deaths" else 0))
    if got.get("channel") and got["channel"] != slack.settings().get("channel_id") and row["channel"] == slack.settings().get("channel"):
        slack.remember(channel_id=got["channel"])
    return None


def deliver(patience: float = 0.0, timeout: int = 10) -> Trouble | None:
    """Send what waits, oldest first, waiting for Slack at most ``patience`` seconds. Returns what stands in the way, if anything."""
    until, trouble = time.monotonic() + patience, None
    while True:
        if (row := _take()) is not None:
            trouble = _send(row, timeout) or trouble
            if trouble is None and row["kind"] in slack.ITEMS:
                refresh(row["ref"], timeout)  # it may have ended while it was on its way
            if trouble is not None and trouble.kind == "person":
                return trouble
            continue
        with _db() as con:
            first = con.execute("SELECT MIN(after) a FROM said WHERE state='waiting'").fetchone()["a"]
            if first is None:
                return None
            quiet = float(_meta(con, "quiet_until", 0))
            pause = max(first, quiet) - time.time()
        if time.monotonic() + pause > until:
            return trouble or Trouble("later", "Slack could not be reached the last time", error="ratelimited" if quiet > first else "")
        time.sleep(max(0.05, pause))


def refresh(ref: str = "", timeout: int = 10) -> None:
    """Bring messages up to date that show something open: the ones about ``ref``, or all."""
    now = time.time()
    like = f"%{ref}%"
    rows = _rows("state='up' AND (ref=? OR data LIKE ?)", ref, like) if ref else _rows("state='up' AND after<=?", now)
    for row in rows:
        try:
            text, blocks, still = compose(row)
        except Exception:  # noqa: BLE001 - the thing can't be read now; the message stays as it is
            continue
        data = json.loads(row["data"])
        if row["kind"] == "deaths":
            still = now - max(g["last"] for g in data["groups"].values()) < A_DAY / 4
        elif now - row["made"] > 2 * A_DAY:
            still = False
        mark, pause = _print(text, blocks), 0.0
        if mark != row["shown"]:
            try:
                slack.ask("chat.update", timeout=timeout, channel=row["channel"], ts=row["ts"], text=text, blocks=blocks)
            except Trouble as t:
                if t.kind in ("later", "unsure"):
                    if t.error == "ratelimited":
                        _hush(now + t.wait)
                    _change(row["n"], after=now + max(5.0, t.wait))
                    return
                still = False  # the message was deleted, or may not be changed any more
            if row["kind"] == "deaths":
                pause = min(300.0, 15.0 * 2 ** int(data.get("edits") or 0))
                _change_data(row["n"], lambda d: d.update(edits=int(d.get("edits") or 0) + 1))
        elif still:
            continue
        if not _settle(row, shown=mark, state="up" if still else "closed", after=now + pause) and len(rows) < 1000:
            _change(row["n"], shown="", state="up")  # what stands there may be this older text: once more, as things are now
            rows += _rows("n=?", row["n"])


def _change_data(n: int, how: Callable[[dict], object]) -> None:
    with _db() as con:
        data = json.loads(con.execute("SELECT data FROM said WHERE n=?", [n]).fetchone()["data"])
        how(data)
        con.execute("UPDATE said SET data=? WHERE n=?", [json.dumps(data), n])


def _aside(what: Callable[[], object]) -> None:
    """Talk to Slack next to the command. It ends when Slack does, and the program waits a few seconds for it at most."""
    def go() -> None:
        with contextlib.suppress(Exception):
            what()

    threading.Thread(target=go, name="slack-post").start()


def _say_later(kind: str, ref: str, data: dict) -> None:
    try:
        if slack.configured():
            _add(kind, ref, data)
            _aside(lambda: deliver(patience=4, timeout=4))
    except Exception:  # noqa: BLE001 - a full disk, say: what the person is doing goes on without the channel
        pass


def changed(ref: str) -> None:
    """Something that may be shown in the channel has ended or moved on, here or at a terminal: its messages say so."""
    with contextlib.suppress(Exception):
        if ref and slack.configured() and _rows("ref=? OR data LIKE ?", ref, f"%{ref}%"):
            _aside(lambda: (deliver(timeout=4), refresh(ref, 4)))


def _connected() -> bool:
    try:
        return slack.configured()
    except Exception:  # noqa: BLE001 - a locked keychain, say
        return False


def change(record: dict) -> None:
    """A change is on its undo timer."""
    if not _connected():
        return
    names = [f"{record.get('namespace')}/{c['name']}" for c in record.get("changes") or []]
    until = time.strftime("%H:%M", time.localtime(record.get("deadline") or 0))
    _say_later("change", record["id"], {
        **{k: record.get(k) for k in ("id", "namespace", "context", "by", "deadline", "status", "cluster_timer")},
        "changes": [{"name": c["name"], "words": c.get("words") or []} for c in record.get("changes") or []], "from": _here(),
        "text": f"{clean(names[0] if names else record['id'], 80)} was changed and is on an undo timer until {until}"})


def test(sid: str, agent: str = "") -> None:
    """A fix waits for a person to approve its test."""
    if _connected():
        _say_later("test", sid, {"agent": agent, "from": _here(), "text": f"A test waits for a person: {sid}"})


def verdict(sid: str, view: dict) -> None:
    """A test is over. A changed message makes no sound, so the result is one of its own, to whoever asked for the test."""
    if not _connected():
        return
    changed(sid)
    words, who = clean(view.get("words") or view.get("outcome") or "", 40), did_by(sid)
    ship = f"\nSend it to production at a terminal: `sniffdog referee promote {sid}`" if (
        view.get("outcome") == "confirmed" and (view.get("on_copy") is not False or view.get("part")) and not view.get("promotion")) else ""
    said = f"{f'<@{who}> ' if who else ''}the test of `{sid}` is over: *{words}*\n{clean(view.get('sentence') or '', 600)}{ship}"
    with contextlib.suppress(Exception):
        if _rows("ref=? OR data LIKE ?", sid, f"%{sid}%"):
            _say_later("plain", f"verdict:{sid}", {"text": f"The test of {sid} is over: {words}", "blocks": [slack._section(said)]})


def did_by(ref: str) -> str:
    return (did(ref) or {}).get("user") or ""


def _here() -> dict:
    try:
        return slack.here()
    except Exception:  # noqa: BLE001 - no kubeconfig: the message says less about where it comes from
        return {}


def now(kind: str, data: dict, patience: float = 8.0) -> tuple[str, str]:
    """Post one message while the person waits. Returns ("sent", ""), ("kept", why: it is sent later) or ("stuck", why: somebody has
    to do something)."""
    try:
        n = _add(kind, "", {**data, "from": _here()})
        trouble = deliver(patience=patience, timeout=8)
        row = _rows("n=?", n)[0]
    except Exception as exc:  # noqa: BLE001
        return "stuck", f"{type(exc).__name__}: {slack._first(exc)}"
    if row["state"] in ("up", "closed"):
        return "sent", ""
    if row["state"] == "dropped" or (trouble is not None and trouble.kind == "person"):
        return "stuck", row["why"] or str(trouble)
    return "kept", row["why"] or str(trouble or "")


# ── after a press ────────────────────────────────────────────────────────────

def answered(payload: dict, ref: str, said: str) -> None:
    """A button did something: every message about it says what, who and when."""
    message, where = payload.get("message") or {}, (payload.get("channel") or {}).get("id") or ""
    mine = _rows("channel=? AND ts=?", where, message.get("ts") or "-")
    refresh(ref)
    if mine and (mine[0]["ref"] == ref or ref in mine[0]["data"]):
        return
    blocks = slack.swapped(message.get("blocks") or [], ref, said)  # another computer sent it, or an older version did
    slack.ask("chat.update", channel=where, ts=message.get("ts"), text=message.get("text") or "Sniffdog", blocks=blocks)


def whisper(payload: dict, said: str) -> None:
    """Said to the person who pressed, and to nobody else."""
    if url := payload.get("response_url"):
        from slack_sdk.webhook import WebhookClient

        c = WebhookClient(url, timeout=5, ssl=slack.client("-").ssl, logger=slack._quiet(), retry_handlers=[])
        c.proxy = slack._proxy(url)
        c.send(text=said, response_type="ephemeral", replace_original=False)


# ── the brief ────────────────────────────────────────────────────────────────

def brief(b: dict, timers: list[dict], context: str, at: float, with_logs: bool = False) -> dict:
    """The brief as one message: what waits for somebody first, with buttons, then what died, what is coming and what was noticed."""
    from .brief_cli import slack_payload
    from .reports import open_sandboxes, waiting_approval, waiting_tests

    said = slack_payload(b, context, at, with_logs=with_logs)
    items: list = [["change", t["id"], {**t, "deadline": at + t.get("left", 0)}] for t in timers[:5]]
    items += [["test", s["id"], {"agent": s.get("agent")}] for s in waiting_tests()[:3]]
    items += [["sandbox", s["id"], {"source": s.get("source")}] for s in open_sandboxes(at)[:3]]
    own = [f for f in waiting_approval() if str(f.get("id") or "").startswith("fc_")]
    rest = said["blocks"][1:]
    if own:
        rest.insert(0, slack._section([":raised_hand: *A fix waits for a person*, at a terminal", *[
            f"• {clean(f.get('workload') or '', 80)}: `sniffdog review {f['id']}`" for f in own[:3]]]))
    s = b.get("savings") or {}
    if s.get("items"):
        from backend.harness.pricing import usd

        rest.append(slack._context(clean(f"could save about {usd(s['total'])} a month across {s['count']} workloads ({s['basis']})", 300)))
    return {"text": said["text"], "top": said["blocks"][:1], "items": items, "rest": rest[:20]}


def markdown(text: str, whole: str) -> list[dict]:
    """A longer text (a shift handover) in Slack's own Markdown block, cut at the end of a line when it is over the limit."""
    from backend.harness.masking import mask_text

    text = mask_text(text, random=False).replace("<", "&lt;")
    if len(text) <= 11_500:
        return [{"type": "markdown", "text": text}]
    kept = text[:11_500].rsplit("\n", 1)[0]
    left = text[len(kept):].count("\n")
    return [{"type": "markdown", "text": kept}, slack._context(f"cut here: {left} more lines. All of it: `{whole}`")]


# ── deaths ───────────────────────────────────────────────────────────────────

def _group_line(g: dict) -> str:
    name = clean(g["who"], 100) + (f" ({clean(g['container'], 40)})" if g.get("container") else "")
    how = clean(g["reason"], 40) + (f" (exit {g['exit']})" if g.get("exit") not in (None, 0) and g["reason"] != "OOMKilled" else "")
    times = f"{g['n']} times since {when(g['first'], day=True)}, last {when(g['last'])}" if g["n"] > 1 else f"at {when(g['last'], day=True)}"
    return f"*{name}* {how}, {times}"


def deaths_blocks(data: dict) -> list[dict]:
    groups = sorted(data["groups"].values(), key=lambda g: (-g["n"], -g["last"]))
    where = f"{clean(data.get('cluster') or 'this cluster', 60)} · why: `sniffdog brief --since 1h`"
    if len(groups) == 1:
        g = groups[0]
        blocks = [slack._section(f":skull: {_group_line(g)}")]
        if g.get("logs"):
            blocks.append(slack._logs(g["logs"]))
        elif g.get("kept"):
            where = f"its last {g['kept']} log lines are kept · " + where
        return [*blocks, slack._context(where)]
    first = min(g["first"] for g in groups)
    more = len(groups) - 10 + int(data.get("more") or 0)
    lines = [f":skull: *{len(groups) + int(data.get('more') or 0)} workloads had deaths* since {when(first, day=True)}",
             *[f"• {_group_line(g)}" for g in groups[:10]], *([f"_and {more} more_"] if more > 0 else [])]
    return [slack._section(lines), slack._context(where)]


class Watch:
    """Which computer speaks for a cluster in the channel (see the top of this file)."""

    RENEW, DEAD, AHEAD, LOOK = 300.0, 450.0, 900.0, 60.0
    MARK = re.compile(r"\(watch ([0-9a-f]{8})-([0-9a-f]{8})\)")

    def __init__(self, cluster: str, mark: str) -> None:
        self.name, self.run = cluster, uuid.uuid4().hex[:8]
        self.cluster = hashlib.sha256(f"{mark} {slack.settings().get('channel')}".encode()).hexdigest()[:8]  # and for which channel
        self.speaks: bool | None = None  # None: not known yet
        self.other = ""  # who does, when it is not this one
        self.renewed = 0.0  # when this one last said that it is here
        self.heard = 0.0  # when the other one was last known to be there
        self.next, self.failed = 0.0, 0

    def _list(self) -> list[dict]:
        out = []
        for r in slack.ask("chat.scheduledMessages.list", limit=100).get("scheduled_messages") or []:
            if (m := self.MARK.search(r.get("text") or "")) and m[1] == self.cluster:
                host = re.search(r" on (\S+) has not been", r["text"])
                out.append({"id": str(r["id"]), "where": r["channel_id"], "run": m[2], "at": float(r.get("date_created") or 0), "host": host[1] if host else "another computer"})
        return sorted(out, key=lambda r: (r["at"], r["id"]))

    def _drop(self, rows: list[dict]) -> None:
        for r in rows:
            with contextlib.suppress(Trouble):  # posted already, or taken away by the other one
                slack.ask("chat.deleteScheduledMessage", channel=r["where"], scheduled_message_id=r["id"])

    def turn(self) -> None:
        if time.monotonic() < self.next:
            return
        now = slack.slack_time()
        try:
            rows = self._list()
            now = slack.slack_time()
            mine = [r for r in rows if r["run"] == self.run]
            there = [r for r in rows if r["run"] != self.run and now - r["at"] < self.DEAD]
            if there and not mine:  # it speaks, or it took over while this one was away
                self.speaks, self.other, self.heard = False, there[-1]["host"], now
                self.next = time.monotonic() + self.LOOK
                return
            slack.ask("chat.scheduleMessage", channel=slack.channel(), post_at=int(now + self.AHEAD), text=(
                f":zzz: Nobody is watching {clean(self.name, 60)} any more: `sniffdog brief --live` on {socket.gethostname()[:40].replace(' ', '-')} "
                f"has not been heard from since {when(now)} (asleep, offline or closed). Buttons it sent don't work until it is back. What "
                f"it misses, it reads from the cluster afterwards. (watch {self.cluster}-{self.run})"))
            self._drop([r for r in rows if r not in there])
            if not self.speaks and (alive := [r for r in self._list() if now - r["at"] < self.DEAD]) and alive[0]["run"] != self.run:
                self._drop([r for r in alive if r["run"] == self.run])  # two began at once: the first one speaks
                self.speaks, self.other, self.heard = False, alive[0]["host"], now
                self.next = time.monotonic() + self.LOOK
                return
            self.speaks, self.renewed, self.failed = True, now, 0
            self.next = time.monotonic() + self.RENEW
        except Trouble as t:
            self.failed += 1
            self.next = time.monotonic() + (max(20.0, t.wait) if t.kind in ("later", "unsure") else 3600.0)
            if self.speaks is None and (self.failed > 3 or t.kind == "person"):
                self.speaks = True  # it can't be told whether there is another one

    def leave(self) -> None:
        if self.speaks:
            with contextlib.suppress(Exception):
                self._drop([r for r in self._list() if r["run"] == self.run])


_heard: tuple[float, bool] = (0.0, False)


def somebody_listens() -> bool:
    """Whether another computer watches this cluster and holds the connection for this app's buttons. Asked once a minute."""
    global _heard

    if time.monotonic() - _heard[0] < 60 and _heard[0]:
        return _heard[1]
    there = False
    with contextlib.suppress(Exception):
        from backend.harness import kube

        w = Watch("", kube.cluster_mark())
        there = any(slack.slack_time() - r["at"] < w.DEAD for r in w._list())
    _heard = (time.monotonic(), there)
    return there


class Courier:
    """The channel's side of `brief --live`, in a thread of its own: Slack may be slow or away without the recorder noticing."""

    TOGETHER = 4.0  # seconds in which deaths that come at once are gathered

    def __init__(self, cluster: str, mark: str, with_logs: bool = False, on_note: Callable[[str], None] | None = None) -> None:
        self.cluster, self.with_logs, self.on_note = cluster, with_logs, on_note or (lambda m: None)
        self.watch = Watch(cluster, mark)
        self.q: "queue.SimpleQueue[dict]" = queue.SimpleQueue()
        self.new: list[dict] = []
        self.trouble, self.next_look = "", 0.0
        self._stop, self._thread = threading.Event(), None

    def died(self, d: dict) -> None:
        logs = d.get("logs") or []
        self.q.put({k: d.get(k) for k in ("namespace", "workload", "pod", "reason", "exit_code")} | {
            "container": "" if d.get("alone") else d.get("container"), "at": float(d.get("finished") or time.time()), "seen": time.time(),
            "kept": len(logs), "logs": [str(x)[:200] for x in logs[-5:]] if self.with_logs else []})

    def back(self, since: float, until: float, deaths: int, why: str) -> None:
        """The recorder could not see the cluster for a while."""
        if self.watch.speaks is not False and until - since >= 600:
            read = f"{deaths} {'death was' if deaths == 1 else 'deaths were'} read from the cluster afterwards" if deaths else \
                "the cluster remembers no death from that time"
            self._plain(f":eyes: {clean(self.cluster, 60)} is watched again. From {when(since, day=True)} to {when(until, day=True)} it was not "
                        f"({clean(why, 80)}); {read}.", f"{self.cluster} is watched again")

    def _plain(self, said: str, text: str) -> None:
        with contextlib.suppress(Exception):
            _add("plain", "", {"text": text, "blocks": [slack._section(said)]})

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="slack-courier")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.5):
            try:
                self.turn()
            except Exception as exc:  # noqa: BLE001 - a full disk, say: tried again in a moment
                self._say(f"{type(exc).__name__}: {slack._first(exc)}")
                self._stop.wait(5)

    def _say(self, trouble: str) -> None:
        if trouble and not self.trouble:
            self.on_note(f"messages are kept and sent later: {trouble}")
        elif self.trouble and not trouble:
            self.on_note("messages arrive again")
        self.trouble = trouble

    def turn(self) -> None:
        was, gone = self.watch.speaks, self.watch.other
        self.watch.turn()
        while not self.q.empty():
            self.new.append(self.q.get())
        if self.watch.speaks is False:
            if was is not False:
                self.on_note(f"{self.watch.other} watches this cluster too and tells the channel about deaths; here they are recorded")
            self.new = [d for d in self.new if d["seen"] > self.watch.heard - Watch.LOOK][-500:]  # in case it stops
        elif self.watch.speaks:
            if was is False:
                since = self.watch.heard
                self.new = [d for d in self.new if d["seen"] > since]
                self.on_note(f"{gone} has stopped watching; this computer tells the channel now")
            if self.new and time.time() - self.new[0]["seen"] >= self.TOGETHER:
                self._fold(self.new)
                self.new = []
        trouble = deliver()
        if time.monotonic() >= self.next_look:
            refresh()
            self.next_look = time.monotonic() + 3
        self._say(str(trouble) if trouble and trouble.error != "ratelimited" else "")  # (to wait a second for one's turn is no trouble)

    def _fold(self, deaths: list[dict]) -> None:
        """Count deaths into the messages that are about the same thing; new ones for the rest."""
        now, groups = time.time(), {}
        for d in deaths:
            key = "|".join(str(d.get(k) or "") for k in ("namespace", "workload", "container", "reason"))
            g = groups.setdefault(key, {"who": f"{d['namespace']}/{d.get('workload') or d['pod']}", "container": d.get("container") or "",
                                        "reason": str(d.get("reason") or "died"), "n": 0, "first": d["at"], "last": d["at"]})
            g.update(n=g["n"] + 1, first=min(g["first"], d["at"]), last=max(g["last"], d["at"]), exit=d.get("exit_code"), kept=d["kept"],
                     logs=d["logs"])
        mine = f"deaths:{self.watch.cluster}"
        cards = [(r, json.loads(r["data"])) for r in reversed(_rows("kind='deaths' AND ref=? AND made>? AND state IN ('waiting','sending','up')",
                                                                  mine, now - A_DAY))]
        fresh = {}
        for key, g in groups.items():
            row = next((r for r, data in cards if key in data["groups"] and now - data["groups"][key]["last"] < A_DAY / 4), None)
            if row is None:
                fresh[key] = g
            else:
                _change_data(row["n"], lambda data, key=key, g=g: _count(data, key, g))
        if not fresh:
            return
        shared = next((r for r, data in cards if data.get("shared") and now - r["made"] < 1800), None)
        if shared is not None:
            _change_data(shared["n"], lambda data: [_count(data, k, g) for k, g in fresh.items()])
        elif len(fresh) > 3 or len(fresh) + sum(now - r["made"] < 300 for r, _ in cards) > 5:
            data = {"groups": {}, "shared": True, "cluster": self.cluster, "text": f"{len(fresh)} workloads had deaths in {self.cluster}"}
            for k, g in fresh.items():
                _count(data, k, g)
            _add("deaths", mine, data)
        else:
            for k, g in fresh.items():
                _add("deaths", mine, {"groups": {k: g}, "cluster": self.cluster, "text": f"{clean(g['who'], 100)} died: {clean(g['reason'], 40)}"})

    def stop(self, patience: float = 5.0) -> None:
        """The program ends: what waits is sent if Slack takes it quickly, the buttons go, and the notice is taken back."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(patience)
        until = time.monotonic() + patience
        with contextlib.suppress(Exception):
            if self.watch.speaks and (deaths := self.new + [self.q.get() for _ in range(self.q.qsize())]):
                self._fold(deaths)
            self.watch.leave()
            deliver(patience=1, timeout=4)
            for row in _rows("state='up' AND kind IN ('change','test','sandbox','brief')"):
                if time.monotonic() < until and row["ts"]:
                    refresh(row["ref"] or json.loads(row["data"])["items"][0][1], 4)


def _count(data: dict, key: str, g: dict) -> None:
    old = data["groups"].get(key)
    if old is None and len(data["groups"]) >= 200:
        data["more"] = int(data.get("more") or 0) + 1
    else:
        data["groups"][key] = g if old is None else {**old, **g, "n": old["n"] + g["n"], "first": min(old["first"], g["first"]),
                                                     "last": max(old["last"], g["last"])}
