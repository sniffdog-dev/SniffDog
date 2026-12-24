"""A pretend Slack over real HTTP and a real WebSocket, for Slack's own client library: the part of it that Sniffdog uses.

What it answers and refuses follows docs.slack.dev as of December 2026 (chat.postMessage, chat.update, auth.test,
apps.connections.open, Socket Mode, Block Kit's limits, rate limits, response_url). People are played by the test:

    with PretendSlack() as slack:
        slack.channel("oncall")
        ...                                   # Sniffdog posts
        slack.press("Undo now", by="ana")     # -> True when some computer answered within three seconds
        assert "undone by" in slack.last.words
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import itertools
import json
import random
import socket
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

BOT, APP = "xoxb-1-pretend-bot-token", "xapp-1-A0PRETEND-1-pretend-app-token"
_IDS = itertools.count(1)


@dataclass
class App:
    """One Slack app of the workspace, with its two tokens."""

    id: str = "A0PRETEND"
    name: str = "sniffdog"
    bot: str = BOT
    app: str = APP
    scopes: set = field(default_factory=lambda: {"chat:write", "chat:write.public"})
    app_scopes: set = field(default_factory=lambda: {"connections:write"})
    state: str = ""  # an error every call with its tokens gets: token_revoked, account_inactive, token_expired
    socket_mode: bool = True
    interactive: bool = True


@dataclass
class Channel:
    id: str
    name: str
    private: bool = False
    members: set = field(default_factory=set)  # app ids
    state: str = ""  # an error every post gets: is_archived, restricted_action_read_only_channel


@dataclass
class Message:
    channel: str
    ts: str
    app: App
    text: str
    blocks: list
    thread: str = ""
    at: float = 0.0
    edits: int = 0
    metadata: dict | None = None
    key: str = ""

    @property
    def words(self) -> str:
        """Everything a person reads in it."""
        out = []
        for b in self.blocks:
            if isinstance(b.get("text"), dict):
                out.append(b["text"]["text"])
            elif isinstance(b.get("text"), str):
                out.append(b["text"])
            out += [f["text"] for f in b.get("fields") or []]
            for e in b.get("elements") or []:
                out.append(f"[{e['text']['text']}]" if e.get("type") == "button" else e.get("text", ""))
        return "\n".join(out) or self.text

    @property
    def buttons(self) -> list[dict]:
        return [e for b in self.blocks for e in b.get("elements") or [] if e.get("type") == "button"]


class Wire:
    """One WebSocket that a computer holds open."""

    def __init__(self, slack: "PretendSlack", app: App, sock: socket.socket) -> None:
        self.slack, self.app, self.sock, self.open = slack, app, sock, True
        self.frozen = False  # the way there is gone, but nobody has noticed: nothing arrives and nothing is answered
        self.acked: dict[str, float] = {}
        self.lock = threading.Lock()

    def send(self, data: dict | bytes, op: int = 1) -> None:
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        head = bytes([0x80 | op]) + (bytes([len(raw)]) if len(raw) < 126 else bytes([126]) + struct.pack(">H", len(raw))
                                     if len(raw) < 65536 else bytes([127]) + struct.pack(">Q", len(raw)))
        with self.lock:
            self.sock.sendall(head + raw)

    def _exactly(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            more = self.sock.recv(n - len(out))
            if not more:
                raise ConnectionError
            out += more
        return out

    def serve(self) -> None:
        try:
            while self.open and not self.slack.closed.is_set():
                a, b = self._exactly(2)
                n = b & 127
                n = struct.unpack(">H", self._exactly(2))[0] if n == 126 else struct.unpack(">Q", self._exactly(8))[0] if n == 127 else n
                mask = self._exactly(4) if b & 128 else b"\0\0\0\0"
                raw = bytes(c ^ mask[i % 4] for i, c in enumerate(self._exactly(n)))
                if self.frozen:
                    continue
                if a & 15 == 8:
                    break
                if a & 15 == 9:
                    self.send(raw, 10)
                elif a & 15 == 1:
                    said = json.loads(raw or b"{}")
                    self.acked[said.get("envelope_id", "")] = time.time()
        except (OSError, ConnectionError, ValueError):
            pass
        finally:
            self.close()

    def close(self) -> None:
        self.open = False
        if self in self.slack.wires:
            self.slack.wires.remove(self)
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class Refused(Exception):
    def __init__(self, error: str, **more) -> None:
        self.body = {"ok": False, "error": error, **more}


def check_blocks(blocks) -> None:
    """Block Kit's limits, as the real one refuses them."""
    def no(why: str, where: str) -> None:
        raise Refused("invalid_blocks", errors=[f"{why} [json-pointer:{where}]"], response_metadata={"messages": [f"[ERROR] {why}"]})

    def text(t, longest: int, where: str, kinds=("mrkdwn", "plain_text")) -> None:
        if not isinstance(t, dict) or t.get("type") not in kinds:
            no("invalid text object", where)
        if not 1 <= len(t.get("text") or "") <= longest:
            no(f"must be between 1 and {longest} characters", f"{where}/text")

    if not isinstance(blocks, list):
        raise Refused("invalid_blocks_format")
    if len(blocks) > 50:
        no("no more than 50 items allowed", "/blocks")
    markdown = 0
    for i, b in enumerate(blocks):
        at = f"/blocks/{i}"
        if len(b.get("block_id") or "") > 255:
            no("must be less than 256 characters", f"{at}/block_id")
        if b.get("type") == "section":
            if "text" in b:
                text(b["text"], 3000, f"{at}/text")
            elif not b.get("fields"):
                no("missing required field: text", at)
            for j, f in enumerate(b.get("fields") or []):
                text(f, 2000, f"{at}/fields/{j}")
        elif b.get("type") == "context":
            if not 1 <= len(b.get("elements") or []) <= 10:
                no("between 1 and 10 elements", f"{at}/elements")
            for j, e in enumerate(b["elements"]):
                text(e, 3000, f"{at}/elements/{j}")
        elif b.get("type") == "actions":
            if not 1 <= len(b.get("elements") or []) <= 25:
                no("between 1 and 25 elements", f"{at}/elements")
            seen = set()
            for j, e in enumerate(b["elements"]):
                text(e.get("text"), 75, f"{at}/elements/{j}/text", ("plain_text",))
                if len(e.get("action_id") or "") > 255 or e.get("action_id") in seen:
                    no("action_id must be unique and less than 256 characters", f"{at}/elements/{j}/action_id")
                seen.add(e.get("action_id"))
                if len(e.get("value") or "") > 2000:
                    no("must be less than 2001 characters", f"{at}/elements/{j}/value")
                if e.get("style") not in (None, "primary", "danger"):
                    no("style must be primary or danger", f"{at}/elements/{j}/style")
                if e.get("confirm"):
                    text(e["confirm"].get("title"), 100, f"{at}/elements/{j}/confirm/title", ("plain_text",))
                    text(e["confirm"].get("text"), 300, f"{at}/elements/{j}/confirm/text")
        elif b.get("type") == "header":
            text(b.get("text"), 150, f"{at}/text", ("plain_text",))
        elif b.get("type") == "markdown":
            markdown += len(b.get("text") or "")
            if not b.get("text") or markdown > 12000:
                no("markdown is limited to 12000 characters", f"{at}/text")
        elif b.get("type") != "divider":
            no(f"unsupported type: {b.get('type')}", at)
    if len(json.dumps(blocks)) > 100_000:
        raise Refused("msg_blocks_too_long")


class PretendSlack:
    def __init__(self, port: int = 0) -> None:
        self.apps = [App()]
        self.channels: dict[str, Channel] = {}
        self.messages: list[Message] = []
        self.whispers: list[tuple[str, str]] = []  # (who saw it, what)
        self.scheduled: list[dict] = []  # what it posts by itself when the time comes
        self.knows_keys = True  # whether client_msg_id keeps a message from standing there twice
        self.ahead = 0.0  # seconds its clock is ahead of this computer's
        self.calls: list[tuple[float, str, dict]] = []
        self.wires: list[Wire] = []
        self.fault = None  # (method, params) -> None | "cut" | "hang" | (status, body, headers), asked before anything else
        self.burst, self._bucket = 10, {}  # posts to one channel at once, before it is one a second
        self.closed, self.lock = threading.Event(), threading.RLock()
        self.server = _Server(("127.0.0.1", port), _Handler)
        self.server.slack = self
        self.at = f"127.0.0.1:{self.server.server_address[1]}"
        self.url = f"http://{self.at}/api/"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def now(self) -> float:
        return time.time() + self.ahead

    def post_what_is_due(self, at: float | None = None) -> list["Message"]:
        """Its clock goes on (to ``at``): scheduled messages whose time has come are posted."""
        due = [s for s in self.scheduled if s["post_at"] <= (at or self.now())]
        self.scheduled = [s for s in self.scheduled if s not in due]
        out = []
        for s in due:
            self.messages.append(Message(s["channel_id"], f"{s['post_at']}.{next(_IDS):06d}", s["app"], s["text"], [], at=time.time()))
            out.append(self.messages[-1])
        return out

    def __enter__(self) -> "PretendSlack":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        self.closed.set()
        for w in list(self.wires):
            w.close()
        self.server.shutdown()
        self.server.server_close()

    # ── the workspace ──

    def channel(self, name: str, *, private: bool = False, member: bool = False, state: str = "") -> Channel:
        c = Channel(f"{'G' if private else 'C'}0{next(_IDS):08d}", name, private, {self.apps[0].id} if member else set(), state)
        self.channels[c.id] = c
        return c

    def in_channel(self, name: str) -> list[Message]:
        ids = {c.id for c in self.channels.values() if c.name == name}
        return [m for m in self.messages if m.channel in ids]

    @property
    def last(self) -> Message:
        return self.messages[-1]

    def press(self, label: str, *, by: str = "ana", on: Message | None = None, wait: float = 3.0, sent: float | None = None,
              to: Wire | None = None, company: str = "T0ACME") -> bool:
        """Somebody presses a button. Slack hands it to any one of the open connections of the app, and shows an error to the
        person when nobody has answered after three seconds. ``company``: where they are from, in a channel shared with others."""
        on = on or next(m for m in reversed(self.messages) if any(b["text"]["text"] == label for b in m.buttons))
        b = next(b for b in on.buttons if b["text"]["text"] == label)
        wires = [w for w in self.wires if w.app is on.app and w.open]
        if not wires or not on.app.interactive:
            return False
        wire, envelope = to or random.choice(wires), f"env-{next(_IDS)}"
        user = {"id": self.user_id(by), "username": by, "name": by, "team_id": company}
        ticket = f"r{next(_IDS)}"
        self.server.replies[ticket] = [user["id"], 5, on]
        c = self.channels[on.channel]
        payload = {"type": "block_actions", "user": user, "api_app_id": on.app.id, "token": "x", "trigger_id": "1.2.3",
                   "team": {"id": "T0ACME", "domain": "acme"}, "container": {"type": "message", "message_ts": on.ts, "channel_id": on.channel},
                   "channel": {"id": c.id, "name": "privategroup" if c.private else c.name},
                   "message": {"type": "message", "ts": on.ts, "text": on.text, "blocks": json.loads(json.dumps(on.blocks)), "app_id": on.app.id},
                   "response_url": f"http://{self.at}/respond/{ticket}",
                   "actions": [{"type": "button", "action_id": b["action_id"], "block_id": "b", "text": b["text"], "value": b.get("value", ""),
                                "action_ts": f"{time.time() if sent is None else sent:.6f}"}]}
        try:
            wire.send({"type": "interactive", "envelope_id": envelope, "accepts_response_payload": False, "payload": payload})
        except OSError:
            return False
        until = time.time() + wait
        while time.time() < until:
            if envelope in wire.acked:
                return True
            time.sleep(0.01)
        return False

    @staticmethod
    def user_id(name: str) -> str:
        return f"U{abs(int(hashlib.sha256(name.encode()).hexdigest()[:8], 16)):010d}"

    # ── its methods ──

    def app_of(self, token: str, kind: str) -> App:
        found = next((a for a in self.apps if token in (a.bot, a.app)), None)
        if found is None:
            raise Refused("invalid_auth")
        if found.state:
            raise Refused(found.state)
        if token != getattr(found, kind):
            raise Refused("not_allowed_token_type")
        return found

    def _channel(self, app: App, wanted: str) -> Channel:
        c = self.channels.get(wanted) or next((c for c in self.channels.values() if c.name == wanted.lstrip("#") and not c.private), None)
        if c is None or c.private and app.id not in c.members:
            raise Refused("channel_not_found")
        if app.id not in c.members and "chat:write.public" not in app.scopes:
            raise Refused("not_in_channel")
        if c.state:
            raise Refused(c.state)
        return c

    def _may_post(self, channel: str) -> None:
        now = time.time()
        level, last = self._bucket.get(channel, (float(self.burst), now))
        level = min(float(self.burst), level + (now - last))
        if level < 1:
            self._bucket[channel] = (level, now)
            raise Refused("ratelimited", retry=1)
        self._bucket[channel] = (level - 1, now)

    def _said(self, app: App, m: Message) -> dict:
        return {"type": "message", "subtype": "bot_message", "text": m.text, "ts": m.ts, "app_id": app.id, "bot_id": f"B{app.id[1:]}",
                "blocks": m.blocks, "bot_profile": {"app_id": app.id, "name": app.name}}

    def call(self, method: str, token: str, p: dict) -> dict:
        if method == "apps.connections.open":
            app = self.app_of(token, "app")
            if "connections:write" not in app.app_scopes:
                raise Refused("missing_scope", needed="connections:write", provided=",".join(sorted(app.app_scopes)))
            ticket = f"t{next(_IDS)}"
            self.server.tickets[ticket] = app
            return {"url": f"ws://{self.at}/link/?ticket={ticket}&app_id={app.id}"}
        app = self.app_of(token, "bot")
        if method == "auth.test":
            return {"url": "https://acme.slack.com/", "team": "acme", "user": app.name, "team_id": "T0ACME", "user_id": f"U{app.id[1:]}",
                    "bot_id": f"B{app.id[1:]}", "is_enterprise_install": False}
        if "chat:write" not in app.scopes:
            raise Refused("missing_scope", needed="chat:write", provided=",".join(sorted(app.scopes)) or "none")
        blocks = p.get("blocks")
        blocks = json.loads(blocks) if isinstance(blocks, str) else blocks
        if method == "chat.postMessage":
            c = self._channel(app, p.get("channel") or "")
            if not blocks and not p.get("text"):
                raise Refused("no_text")
            if blocks:
                check_blocks(blocks)
            if self.knows_keys and p.get("client_msg_id") and (m := next((m for m in self.messages if m.key == p["client_msg_id"]), None)):
                return {"channel": c.id, "ts": m.ts, "message": self._said(app, m)}
            self._may_post(c.id)
            meta = p.get("metadata")
            m = Message(c.id, f"{time.time():.6f}", app, p.get("text") or "", blocks or [], p.get("thread_ts") or "", time.time(),
                        metadata=json.loads(meta) if isinstance(meta, str) else meta, key=p.get("client_msg_id") or "")
            while any(x.ts == m.ts for x in self.messages):
                m.ts = f"{float(m.ts) + 0.000001:.6f}"
            self.messages.append(m)
            return {"channel": c.id, "ts": m.ts, "message": self._said(app, m)}
        if method == "chat.update":
            m = next((m for m in self.messages if m.channel == p.get("channel") and m.ts == p.get("ts")), None)
            if p.get("channel") not in self.channels:
                raise Refused("channel_not_found")
            if m is None:
                raise Refused("message_not_found")
            if m.app is not app:
                raise Refused("cant_update_message")
            if blocks:
                check_blocks(blocks)
            m.text, m.blocks, m.edits = p.get("text") or m.text, blocks if blocks is not None else m.blocks, m.edits + 1
            return {"channel": m.channel, "ts": m.ts, "text": m.text, "message": self._said(app, m)}
        if method == "chat.scheduleMessage":
            c, at = self._channel(app, p.get("channel") or ""), int(p.get("post_at") or 0)
            if at <= self.now():
                raise Refused("time_in_past")
            if at > self.now() + 120 * 86400:
                raise Refused("time_too_far")
            if sum(s["channel_id"] == c.id and abs(s["post_at"] - at) <= 150 for s in self.scheduled) >= 30:
                raise Refused("restricted_too_many")
            row = {"id": f"Q{next(_IDS):09d}", "channel_id": c.id, "post_at": at, "date_created": int(self.now()), "text": p.get("text") or "", "app": app}
            self.scheduled.append(row)
            return {"channel": c.id, "scheduled_message_id": row["id"], "post_at": at, "message": {"text": row["text"]}}
        if method == "chat.scheduledMessages.list":  # needs no scope; only what the same token scheduled
            if p.get("channel") and p["channel"] not in self.channels:
                raise Refused("invalid_channel")
            return {"scheduled_messages": [{k: v for k, v in s.items() if k != "app"} for s in self.scheduled
                                           if s["app"] is app and p.get("channel") in (None, s["channel_id"])], "response_metadata": {"next_cursor": ""}}
        if method == "chat.deleteScheduledMessage":
            row = next((s for s in self.scheduled if s["id"] == p.get("scheduled_message_id") and s["channel_id"] == p.get("channel")), None)
            if row is None or row["post_at"] - self.now() < 60:
                raise Refused("invalid_scheduled_message_id")
            self.scheduled.remove(row)
            return {}
        raise Refused("unknown_method")

    # ── its moods ──

    def refresh(self) -> None:
        """What it does every few hours: asks for a new connection and ends the old one."""
        for w in list(self.wires):
            w.send({"type": "disconnect", "reason": "refresh_requested", "debug_info": {"host": "wss-1.slack.com"}})
            threading.Timer(1.0, w.close).start()

    def drop(self) -> None:
        for w in list(self.wires):
            w.close()

    def freeze(self) -> None:
        for w in list(self.wires):
            w.frozen = True


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64
    slack: PretendSlack

    def __init__(self, *a) -> None:
        super().__init__(*a)
        self.tickets: dict[str, App] = {}
        self.replies: dict[str, list] = {}

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server

    def log_message(self, *args) -> None:
        pass

    def date_time_string(self, timestamp=None) -> str:
        return super().date_time_string(self.server.slack.now() if timestamp is None else timestamp)

    def _send(self, code: int, body: dict, headers: dict | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        for k, v in {"Content-Type": "application/json", "Content-Length": str(len(raw)), **(headers or {})}.items():  # Date is sent too
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        app = self.server.tickets.pop(dict(urllib.parse.parse_qsl(url.query)).get("ticket", ""), None)
        if url.path != "/link/" or app is None or self.headers.get("Upgrade", "").lower() != "websocket":
            return self._send(404, {"ok": False})
        accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "
                         + accept + b"\r\n\r\n")
        self.wfile.flush()
        slack = self.server.slack
        wire = Wire(slack, app, self.connection)
        slack.wires.append(wire)
        wire.send({"type": "hello", "connection_info": {"app_id": app.id}, "num_connections": sum(w.app is app for w in slack.wires),
                   "debug_info": {"host": "applink-1", "build_number": 54, "approximate_connection_time": 18060}})
        self.close_connection = True
        if not app.socket_mode:
            wire.send({"type": "disconnect", "reason": "link_disabled", "debug_info": {"host": "wss-1.slack.com"}})
            threading.Timer(0.5, wire.close).start()
        wire.serve()

    def do_POST(self) -> None:
        slack, url = self.server.slack, urllib.parse.urlsplit(self.path)
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        kind = self.headers.get("Content-Type", "")
        params = json.loads(raw or b"{}") if "json" in kind else dict(urllib.parse.parse_qsl(raw.decode(), keep_blank_values=True))
        if url.path.startswith("/respond/"):
            return self._respond(slack, url.path.rsplit("/", 1)[1], params)
        method = url.path.removeprefix("/api/")
        token = self.headers.get("Authorization", "").removeprefix("Bearer ") or params.get("token", "")
        slack.calls.append((time.time(), method, params))
        answer = slack.fault(method, params) if slack.fault else None
        if answer in ("cut", "hang"):
            if answer == "hang":
                slack.closed.wait(60)
            self.close_connection = True
            return self.connection.close()
        if answer:
            return self._send(*answer)
        try:
            with slack.lock:
                said = slack.call(method, token, params)
            app = next((a for a in slack.apps if a.bot == token), None)
            self._send(200, {"ok": True, **said}, {"X-OAuth-Scopes": ",".join(sorted(app.scopes))} if app else None)
        except Refused as no:
            if no.body["error"] == "ratelimited":
                return self._send(429, {"ok": False, "error": "ratelimited"}, {"Retry-After": str(no.body.get("retry", 1))})
            self._send(200, no.body)

    def _respond(self, slack: PretendSlack, ticket: str, p: dict) -> None:
        found = self.server.replies.get(ticket)
        if not found or found[1] < 1:
            return self._send(404, {"ok": False, "error": "used_url" if found else "expired_url"})
        found[1] -= 1
        who, _, message = found
        if p.get("replace_original"):
            message.text, message.blocks, message.edits = p.get("text") or message.text, p.get("blocks") or [], message.edits + 1
        else:
            slack.whispers.append((who, p.get("text") or ""))
        self._send(200, {"ok": True})
