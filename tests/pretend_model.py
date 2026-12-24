"""A pretend model provider over real HTTP(S), for running the real program without a key or the internet.

    with Provider([("k8s_get", {"kind": "pods", "namespace": "shop"}), "It ran out of memory."]) as model:
        out = cluster.sniffdog("ask", "why?", **model.local())          # as a model served on this machine
        out = cluster.sniffdog("ask", "why?", **model.behind_a_proxy())  # as api.anthropic.com, api.openai.com...

It speaks OpenAI's and Anthropic's API, streamed or whole. ``script`` is what the model answers, one entry a turn: a text, a
list of tool calls ``(name, arguments)``, or ``(status, body)`` for a refusal; or a function of the request that returns one.
As a proxy it answers for every host with a certificate of its own, as the proxies of large companies do.
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import ssl
import tempfile
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


class Provider:
    def __init__(self, script=("ready",)) -> None:
        self.script, self.turn = script, 0
        self.asked: list[tuple[str, str, dict]] = []  # (host, path, body)
        self.hang = False
        self._closed = threading.Event()
        self._folder = tempfile.TemporaryDirectory(prefix="pretend-model-", ignore_cleanup_errors=True)
        self.folder = Path(self._folder.name)
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._ca = self._certificate("Acme Corp Proxy CA", None)
        self.ca = str(self.folder / "company-ca.pem")
        Path(self.ca).write_bytes(self._ca.public_bytes(serialization.Encoding.PEM))
        self._contexts: dict[str, ssl.SSLContext] = {}
        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.server.provider = self
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def __enter__(self) -> Provider:
        return self

    def __exit__(self, *exc) -> None:
        self._closed.set()
        self.server.shutdown()
        self.server.server_close()
        self._folder.cleanup()

    # ── how the program finds it ──

    def local(self, name: str = "pretend-model") -> dict[str, str]:
        return {"SNIFFDOG_LOCAL_URL": f"{self.url}/v1", "SNIFFDOG_AGENT_MODEL": f"local:{name}"}

    def behind_a_proxy(self, trusted: bool = True) -> dict[str, str]:
        """Every host on the internet is this provider. ``trusted``: the program is told about the proxy's certificate."""
        return {"HTTPS_PROXY": self.url, "HTTP_PROXY": self.url, "NO_PROXY": "127.0.0.1,localhost", **({"SSL_CERT_FILE": self.ca} if trusted else {})}

    # ── certificates ──

    def _certificate(self, name: str, issuer: x509.Certificate | None) -> x509.Certificate:
        now, subject = dt.datetime.now(dt.timezone.utc), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        return (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
                .public_key(self._key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(name.replace(" ", "-"))]), critical=False)
                .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()), critical=False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()), critical=False)
                .sign(self._key, hashes.SHA256()))

    def context(self, host: str) -> ssl.SSLContext:
        if host not in self._contexts:
            pem = self.folder / f"{host}.pem"
            pem.write_bytes(self._certificate(host, self._ca).public_bytes(serialization.Encoding.PEM) + self._key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            self._contexts[host] = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self._contexts[host].load_cert_chain(pem)
        return self._contexts[host]

    # ── what it says ──

    def answer(self, host: str, path: str, body: dict):
        self.asked.append((host, path, body))
        if self.hang:
            self._closed.wait(600)
        if callable(self.script):
            return self.script(host, path, body)
        said = self.script[min(self.turn, len(self.script) - 1)]
        self.turn += 1
        return said


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    provider: Provider

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server
    host = "local"

    def log_message(self, *args) -> None:
        pass

    def do_CONNECT(self) -> None:
        self.host = self.path.split(":")[0]
        self.send_response(200, "Connection established")
        self.end_headers()
        self.wfile.flush()
        try:
            self.connection = self.server.provider.context(self.host).wrap_socket(self.connection, server_side=True)
        except (ssl.SSLError, OSError):  # it does not trust this proxy
            self.close_connection = True
            return
        self.rfile, self.wfile = self.connection.makefile("rb", -1), self.connection.makefile("wb", 0)
        self.close_connection = False

    def _send(self, code: int, body, headers: dict | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        for k, v in {"Content-Type": "application/json", "Content-Length": str(len(data)), **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _events(self, events: list[tuple[str, dict | str]]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for name, data in events:
            text = data if isinstance(data, str) else json.dumps(data)
            self.wfile.write(((f"event: {name}\n" if name else "") + f"data: {text}\n\n").encode())
        self.wfile.flush()
        self.close_connection = True

    def do_GET(self) -> None:
        if self.path.split("?")[0].endswith("/models"):
            said = self.server.provider.answer(self.host, self.path, {}) if callable(self.server.provider.script) else None
            if isinstance(said, tuple):
                return self._send(*said)
            return self._send(200, {"object": "list", "data": [{"id": "pretend-model", "object": "model"}], "models": [{"name": "m"}]})
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        said = self.server.provider.answer(self.host, self.path, body)
        if isinstance(said, tuple):
            return self._send(*said)
        text, calls = (said, []) if isinstance(said, str) else ("", list(said))
        speak = self._anthropic if self.path.split("?")[0].endswith("/messages") else self._openai
        speak(text, calls, bool(body.get("stream")), len(self.server.provider.asked), body)

    def _openai(self, text: str, calls: list, stream: bool, n: int, body: dict) -> None:
        tools = [{"index": i, "id": f"call_{n}_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                 for i, (name, args) in enumerate(calls)]
        if "googleapis" in self.host and "gemini-2" not in body.get("model", ""):  # it signs the first call of a step, and wants that back
            said = body.get("messages") or []
            asked = max((i for i, m in enumerate(said) if m.get("role") == "user"), default=0)
            for i, m in enumerate(said[asked:], asked):
                first = next(iter(m.get("tool_calls") or []), None)
                sign = ((first or {}).get("extra_content") or {}).get("google", {}).get("thought_signature")
                if first and sign not in (f"signed {first['id']}", "skip_thought_signature_validator"):
                    name = first["function"]["name"]
                    return self._send(400, [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": f"Function call `{name}` in the "
                                                       f"`{i + 1}.` content block is missing a `thought_signature`."}}])
            for t in tools[:1]:
                t["extra_content"] = {"google": {"thought_signature": f"signed {t['id']}"}}
        why, usage = "tool_calls" if calls else "stop", {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        head = {"id": f"chatcmpl-{n}", "created": 1, "model": body.get("model", "")}
        if not stream:
            message = {"role": "assistant", "content": text or None, **({"tool_calls": tools} if tools else {})}
            return self._send(200, {**head, "object": "chat.completion", "usage": usage,
                                    "choices": [{"index": 0, "message": message, "finish_reason": why}]})
        head["object"] = "chat.completion.chunk"
        delta = {"role": "assistant", "content": text or None, **({"tool_calls": tools} if tools else {})}
        asked = (body.get("stream_options") or {}).get("include_usage")  # nobody counts the tokens of a stream unasked
        self._events([("", {**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]}),
                      ("", {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": why}]}),
                      *([("", {**head, "choices": [], "usage": usage})] if asked else []), ("", "[DONE]")])

    def _anthropic(self, text: str, calls: list, stream: bool, n: int, body: dict) -> None:
        blocks = ([{"type": "text", "text": text}] if text else []) + [
            {"type": "tool_use", "id": f"toolu_{n}_{i}", "name": name, "input": args} for i, (name, args) in enumerate(calls)]
        why = "tool_use" if calls else "end_turn"
        message = {"id": f"msg_{n}", "type": "message", "role": "assistant", "model": body.get("model", ""), "stop_sequence": None}
        usage = {"input_tokens": 100, "output_tokens": 10}
        if not stream:
            return self._send(200, {**message, "content": blocks, "stop_reason": why, "usage": usage})
        events: list[tuple[str, dict | str]] = [("message_start", {"type": "message_start", "message": {
            **message, "content": [], "stop_reason": None, "usage": usage}})]
        for i, b in enumerate(blocks):
            empty = {**b, "text": ""} if b["type"] == "text" else {**b, "input": {}}
            delta = ({"type": "text_delta", "text": b["text"]} if b["type"] == "text"
                     else {"type": "input_json_delta", "partial_json": json.dumps(b["input"])})
            events += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": empty}),
                       ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
                       ("content_block_stop", {"type": "content_block_stop", "index": i})]
        events += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": why, "stop_sequence": None},
                                      "usage": usage}), ("message_stop", {"type": "message_stop"})]
        self._events(events)
