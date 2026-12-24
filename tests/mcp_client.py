"""The real `sniffdog mcp`, started as a process of its own and spoken to over its pipes the way a coding agent's client does.

    with McpClient([sys.executable, "-m", "sniffdog.cli", "mcp", "--agent", "claude"], env=env) as c:
        found = c.call("what_died", hours=24)
        assert not found.error and found.data["died"]

``answer`` is the person at the client's dialogs: a function from the question to what they choose, or None for a client
that has no dialogs."""

from __future__ import annotations

import itertools
import json
import subprocess
import threading
import time
from dataclasses import dataclass, field
from queue import Empty, Queue


@dataclass
class Answer:
    text: str
    error: bool
    took: float
    progress: list[dict] = field(default_factory=list)

    @property
    def data(self):
        return json.loads(self.text)


class McpClient:
    def __init__(self, argv: list[str], env: dict | None = None, *, cwd: str | None = None, name: str = "claude-code", version: str = "2.1.357",
                 protocol: str = "2025-11-25", answer=None) -> None:
        self.argv, self.env, self.cwd, self.name, self.version, self.protocol, self.answer = argv, env, cwd, name, version, protocol, answer
        self.asked: list[dict] = []  # the dialogs the person saw
        self.log: list[str] = []  # what the server wrote to its log
        self.stray: list[str] = []  # lines on the pipe that are not messages: a client may give up on them
        self._ids, self._waiting, self._progress = itertools.count(1), {}, {}
        self._lock = threading.Lock()

    def __enter__(self) -> "McpClient":
        self.began = time.monotonic()
        self.process = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, cwd=self.cwd)
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=lambda: self.log.extend(ln.decode("utf-8", "replace") for ln in self.process.stderr), daemon=True).start()
        self.hello = self.request("initialize", {
            "protocolVersion": self.protocol, "capabilities": {"elicitation": {"form": {}, "url": {}}} if self.answer else {},
            "clientInfo": {"name": self.name, "version": self.version}})
        self.ready = time.monotonic() - self.began
        self._send({"method": "notifications/initialized"})
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self, wait: float = 10.0) -> int | None:
        """Leave as a client does: close the pipe, and end the process when it does not go by itself."""
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            return self.process.wait(wait)
        except subprocess.TimeoutExpired:
            self.process.kill()
            return None

    # ── messages ──

    def _send(self, message: dict) -> None:
        with self._lock:
            self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode() + b"\n")
            self.process.stdin.flush()

    def _read(self) -> None:
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                self.stray.append(line.decode("utf-8", "replace"))
                continue
            if "method" not in message:
                self._waiting.pop(message.get("id"), Queue()).put(message)
            elif message["method"] == "notifications/progress":
                self._progress.setdefault(message["params"]["progressToken"], []).append(message["params"])
            elif "id" in message:
                threading.Thread(target=self._reply, args=(message,), daemon=True).start()
        for queue in list(self._waiting.values()):
            queue.put({"error": {"message": "the server ended"}})

    def _reply(self, message: dict) -> None:
        if message["method"] == "elicitation/create" and self.answer:
            self.asked.append(message["params"])
            self._send({"id": message["id"], "result": self.answer(message["params"])})
        elif message["method"] == "ping":
            self._send({"id": message["id"], "result": {}})
        else:
            self._send({"id": message["id"], "error": {"code": -32601, "message": "not supported"}})

    def begin(self, method: str, params: dict | None = None) -> tuple[int, Queue]:
        number, queue = next(self._ids), Queue()
        self._waiting[number] = queue
        self._send({"id": number, "method": method, "params": params or {}})
        return number, queue

    def request(self, method: str, params: dict | None = None, timeout: float = 60.0) -> dict:
        _, queue = self.begin(method, params)
        try:
            reply = queue.get(timeout=timeout)
        except Empty:
            raise TimeoutError(f"{method}: no answer within {timeout:g} s\n{''.join(self.log)[-2000:]}") from None
        if "error" in reply:
            raise RuntimeError(f"{method}: {reply['error'].get('message')}\n{''.join(self.log)[-2000:]}")
        return reply["result"]

    def call(self, tool: str, /, *, timeout: float = 60.0, **arguments) -> Answer:
        token, start = f"t{next(self._ids)}", time.monotonic()
        result = self.request("tools/call", {"name": tool, "arguments": arguments, "_meta": {"progressToken": token}}, timeout)
        text = "\n".join(c.get("text", "") for c in result.get("content") or [])
        return Answer(text, bool(result.get("isError")), time.monotonic() - start, self._progress.pop(token, []))
