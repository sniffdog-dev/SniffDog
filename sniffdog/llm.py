"""Model access for the agent: providers, keys, a checked setup, and a fallback chain.

Keys live in the OS keychain (Windows Credential Manager, macOS Keychain, Secret Service), never in
the config file; an environment variable always wins, so CI and containers keep working. The chain
(``~/.sniffdog/llm.json``) is an ordered list of ``provider:model``: when a provider is out of credit,
rejects the key, rate-limits or goes down, the agent moves to the next one and says so.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import ssl
from dataclasses import dataclass, field
from pathlib import Path

from .later import httpx

from . import files
from .backends import HOME, CLIError
from .net import nearby, trusted

SERVICE = "sniffdog"


class NoModel(CLIError):
    """Nothing is set up yet (as opposed to something set up that does not work)."""

    first_run = True


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    env: str
    default_model: str
    keys_url: str
    note: str = ""
    also: str = ""  # another variable that its own libraries read

    def variable(self, env=None) -> str:
        """The variable of the environment that has a key for it now; "" when none has."""
        env = os.environ if env is None else env
        return next((name for name in (self.env, self.also) if name and env.get(name)), "")


PROVIDERS: dict[str, Provider] = {p.id: p for p in (
    Provider("anthropic", "Anthropic (Claude)", "ANTHROPIC_API_KEY", "claude-haiku-5-5",
             "https://console.anthropic.com/settings/keys", "best tool use; Haiku is cheap"),
    Provider("openai", "OpenAI", "OPENAI_API_KEY", "gpt-5.4-mini", "https://platform.openai.com/api-keys"),
    Provider("groq", "Groq", "GROQ_API_KEY", "openai/gpt-oss-120b", "https://console.groq.com/keys",
             "free tier, for a first try: its limit per minute is small"),
    Provider("google", "Google (Gemini)", "GOOGLE_API_KEY", "gemini-3.5-flash-lite",
             "https://aistudio.google.com/apikey", "free tier", also="GEMINI_API_KEY"),
    Provider("openrouter", "OpenRouter (many models, one key)", "OPENROUTER_API_KEY", "openai/gpt-oss-120b",
             "https://openrouter.ai/keys"),
    Provider("opencode", "OpenCode Zen", "SNIFFDOG_LLM_API_KEY", "claude-haiku-5-5",
             "https://opencode.ai/auth", "needs account credit for API use"),
)}

OPENAI_STYLE_BASE = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "opencode": "https://opencode.ai/inference/openai/v1",
}


# how each provider's keys start, most specific first: a pasted key says whose it is
_KEY_PREFIXES = (("sk-ant-", "anthropic"), ("sk-or-", "openrouter"), ("gsk_", "groq"), ("AIza", "google"),
                 ("AQ.", "google"), ("oc_", "opencode"), ("sk-", "openai"))


def detect_provider(key: str) -> str | None:
    """The provider a key belongs to, from how it starts; None when it could be anyone's."""
    key = (key or "").strip()
    return next((provider for prefix, provider in _KEY_PREFIXES if key.startswith(prefix)), None)


# ── keys ────────────────────────────────────────────────────────────────────

def _system_keyring():
    try:
        import keyring
        from keyring.backends import fail

        return None if isinstance(keyring.get_keyring(), fail.Keyring) else keyring
    except Exception:  # noqa: BLE001 - no keychain on this machine: the private file is used
        return None


class KeyStore:
    """Where provider keys live: environment first, then the OS keychain, then a private file."""

    def __init__(self, home: Path | None = None, keyring="auto") -> None:
        self.home = Path(home or HOME)
        self.keyring = _system_keyring() if keyring == "auto" else keyring
        self.file = self.home / "llm-keys.json"

    def _file(self) -> dict:
        try:
            return json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def set(self, provider: str, key: str) -> None:
        if self.keyring is not None:
            try:
                self.keyring.set_password(SERVICE, provider, key)
                return
            except Exception:  # noqa: BLE001 - a locked keychain (over SSH, say): the private file is used
                pass
        files.change(self.file, lambda kept: {**kept, provider: key}, private=True)

    def get(self, provider: str) -> str | None:
        if name := PROVIDERS[provider].variable() if provider in PROVIDERS else "":
            return os.environ[name]
        return self._kept(provider) or self._file().get(provider)

    def _kept(self, provider: str) -> str | None:
        """What the keychain has; nothing when it is locked or gone."""
        try:
            return self.keyring.get_password(SERVICE, provider) if self.keyring is not None else None
        except Exception:  # noqa: BLE001
            return None

    def kept(self, provider: str) -> bool:
        """Whether something was given to Sniffdog under this name, apart from what the environment has."""
        return bool(self._kept(provider)) or provider in self._file()

    def where(self, provider: str) -> str | None:
        if name := PROVIDERS[provider].variable() if provider in PROVIDERS else "":
            return f"the environment ({name})"
        if self._kept(provider):
            return "keychain"
        if provider in self._file():
            return f"file {self.file}"
        return None

    def delete(self, provider: str) -> None:
        if self.keyring is not None:
            try:
                self.keyring.delete_password(SERVICE, provider)
            except Exception:  # noqa: BLE001 - nothing stored there
                pass
        if provider in self._file():
            files.change(self.file, lambda kept: {p: k for p, k in kept.items() if p != provider}, private=True)


def borrowed(spec: str) -> str:
    """For the line that names the model: that its key is one from the environment, which may have been set for something
    else. Empty for a key that was given to Sniffdog."""
    provider = PROVIDERS.get(spec.partition(":")[0])
    name = provider.variable() if provider else ""
    return f"key from {name} in your environment" if name else ""


# ── the chain ───────────────────────────────────────────────────────────────

@dataclass
class LLMConfig:
    chain: list[str] = field(default_factory=list)
    budget_usd: float | None = None
    prices: dict[str, list[float]] = field(default_factory=dict)  # model -> [input, output] USD per 1M tokens
    local_url: str = ""  # an OpenAI-compatible server on this machine, chosen with `sniffdog connect`
    thinking: str = ""  # off, between or adaptive for every model in the chain ("" = not chosen; sniffdog/thinking.py)
    effort: str = ""  # default (send nothing), low, medium, high, xhigh or max ("" = not chosen)

    @staticmethod
    def path() -> Path:
        return HOME / "llm.json"

    @classmethod
    def load(cls, path: Path | None = None) -> "LLMConfig":
        try:
            data = json.loads(Path(path or cls.path()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        return cls(chain=list(data.get("chain") or []), budget_usd=data.get("budget_usd"),
                   prices={k: list(v) for k, v in (data.get("prices") or {}).items()},
                   local_url=str(data.get("local_url") or ""), thinking=str(data.get("thinking") or ""),
                   effort=str(data.get("effort") or ""))

    def save(self, path: Path | None = None) -> Path:
        p = Path(path or self.path())
        data = {"chain": self.chain, **({"budget_usd": self.budget_usd} if self.budget_usd is not None else {}),
                **({"prices": self.prices} if self.prices else {}),
                **({"local_url": self.local_url} if self.local_url else {}),
                **({"thinking": self.thinking} if self.thinking else {}),
                **({"effort": self.effort} if self.effort else {})}
        files.write(p, json.dumps(data, indent=1))
        return p


def resolve_chain(env, config: LLMConfig) -> list[str]:
    """SNIFFDOG_AGENT_MODEL (one spec, or several separated by commas) overrides the saved chain."""
    raw = (env.get("SNIFFDOG_AGENT_MODEL") or "").strip()
    if raw:
        return [s.strip() for s in raw.split(",") if s.strip()]
    return list(config.chain)


def effective_chain(env, config: LLMConfig) -> list[str]:
    """What the agent will use: SNIFFDOG_AGENT_MODEL, else the saved chain, else the first provider whose key is
    already in the environment, so a machine with a key exported needs no setup at all.

    Local first: when a bloodhound model is being served on this machine (mistral.rs or Ollama), it leads the chain
    and the API models stay behind it as fallbacks. SNIFFDOG_LOCAL=off turns that off; an explicit
    SNIFFDOG_AGENT_MODEL is always taken as it is."""
    if (env.get("SNIFFDOG_AGENT_MODEL") or "").strip():
        return resolve_chain(env, config)
    chain = list(config.chain) or next(([f"{p.id}:{p.default_model}"] for p in PROVIDERS.values() if p.variable(env)),
                                       [])
    if (env.get("SNIFFDOG_LOCAL") or "").strip().lower() not in ("off", "0", "no", "false"):
        found = find_local(env)
        if found:
            spec = f"local:{found[1]}"
            chain = [spec, *(s for s in chain if s != spec)]
    return chain


# ── a model served on this machine ──────────────────────────────────────────

# A server that is down refuses at once; one that works may need minutes to read the first question without a GPU. A plain
# number, because newer client libraries refuse an httpx.Timeout.
LOCAL_SECONDS = 600.0
# tokens of one answer, thinking included. Ollama has no limit of its own, and when its room is full it forgets the beginning and goes on: a
# small model that goes round in circles would write for good, and not even know the question any more
LOCAL_ANSWER = 4096
LOCAL_SERVERS = (("mistral.rs", "http://127.0.0.1:1234/v1"), ("Ollama", "http://127.0.0.1:11434/v1"))
_LOCAL: dict[str, tuple[str, str, str] | None] = {}


def find_local(env=None, timeout: float = 0.4) -> tuple[str, str, str] | None:
    """(url, model id, server name) of a bloodhound model served on this machine, or None. Asked once per process:
    a closed port answers in milliseconds, so this costs nothing when there is no local model."""
    env = os.environ if env is None else env
    wanted = (env.get("SNIFFDOG_LOCAL_MODEL") or "").strip()
    configured = (env.get("SNIFFDOG_LOCAL_URL") or "").strip()
    key = f"{configured}|{wanted}"
    if key in _LOCAL:
        return _LOCAL[key]
    found = None
    for name, url in ((("configured", configured),) if configured else ()) + LOCAL_SERVERS:
        try:
            ids = [m.get("id", "") for m in nearby(url.rstrip("/") + "/models", timeout).json().get("data") or []]
        except Exception:  # noqa: BLE001 - nothing listening, or not an OpenAI-style server
            continue
        pick = (wanted if wanted in ids else "") or next((i for i in ids if "bloodhound" in i.lower()), "")
        if pick:
            found = (url, pick, name)
            break
    _LOCAL[key] = found
    return found


def local_url() -> str:
    """Where the model on this machine is served."""
    found = find_local()
    return os.getenv("SNIFFDOG_LOCAL_URL") or LLMConfig.load().local_url or (found[0] if found else LOCAL_SERVERS[0][1])


LEAST_ROOM = 8_000  # tokens: Sniffdog's instructions and tools are about 6,000, before anybody has asked or read anything


def room(spec: str, *, load: bool = False) -> int | None:
    """How many tokens a model on this machine reads at once, as its server has it set up now. None for an API model, and where the
    server doesn't say. Ollama knows it once the model is loaded: ``load`` does that, as the next question would."""
    provider, _, name = spec.partition(":")
    if provider != "local":
        return None
    root = local_url().rstrip("/").removesuffix("/v1").rstrip("/")

    def ask(path: str) -> dict:
        try:
            said = nearby(root + path, 1.5)
            data = said.json() if said.status_code == 200 else {}
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 - another kind of server
            return {}

    def loaded() -> int | None:
        return next((m.get("context_length") for m in ask("/api/ps").get("models") or [] if m.get("name") in (name, f"{name}:latest")), None)

    n = loaded()
    if n is None and load and "models" in ask("/api/ps"):
        try:
            with httpx.Client(timeout=LOCAL_SECONDS, trust_env=False) as http:
                http.post(root + "/api/generate", json={"model": name})
        except httpx.HTTPError:
            return None
        n = loaded()
    if n is None:  # llama.cpp, vLLM, LM Studio
        n = (ask("/props").get("default_generation_settings") or {}).get("n_ctx") or next(
            (m.get("max_model_len") for m in ask("/v1/models").get("data") or [] if m.get("id") == name), None) or next(
            (m.get("loaded_context_length") for m in ask("/api/v0/models").get("data") or [] if m.get("id") == name), None)
    return n if isinstance(n, int) and n > 0 else None


def too_little_room(spec: str, *, load: bool = False) -> str:
    """Why this model can't be used as it is served now; "" when it can. A server cuts a longer text without a word, and the model then
    answers without having seen the question."""
    n = room(spec, load=load)
    if n is None or n >= LEAST_ROOM:
        return ""
    return (f"{spec.partition(':')[2]} on this machine reads only {n:,} tokens at once, and Sniffdog's instructions alone are about 6,000: it "
            f"would answer without having seen your question. {MORE_ROOM}")


# ── checking a key with a real call ──────────────────────────────────────────

@dataclass
class KeyCheck:
    ok: bool
    status: str  # ok | invalid_key | no_credit | no_access | rate_limited | network | error
    detail: str = ""
    models: int = 0
    advice: str = ""


def _another_key(p: "Provider") -> str:
    """How to give Sniffdog another key: one in the environment always comes first, whatever `sniffdog setup` saves."""
    if name := p.variable():
        return (f"It comes from the variable {name} in your environment, which counts before any key saved with `sniffdog setup`: set it "
                f"to a new key ({p.keys_url}), or remove it and run `sniffdog setup`.")
    return f"Create a new key at {p.keys_url} and run `sniffdog setup` again."


def _advice(provider: str, status: str, model: str) -> str:
    p = PROVIDERS[provider]
    return {
        "invalid_key": f"The key was rejected (revoked or mistyped). {_another_key(p)}",
        "no_credit": f"The account has no credit for API calls. Add credit with {p.name}, or add another "
                     "provider as a fallback.",
        "no_access": f"This key can't use {model}. Pick another model, or enable it for your account.",
        "no_model": f"{p.name} doesn't know {model}. Pick another model with `sniffdog setup --model <name>`.",
        "no_tools": f"{model} can't use tools, which Sniffdog needs to look at your cluster. Pick another model.",
        "rate_limited": "The key works but is rate limited right now (often a free-tier daily cap). Try later, "
                        "or add a fallback provider.",
        "network": f"Couldn't reach {p.name}. Check your connection or proxy; the key itself was not tested.",
        "certificate": BEHIND_A_PROXY,
        "outage": f"{p.name} has trouble right now; the key may be fine. Try again shortly.",
        "error": f"{p.name} returned an error; the key may be fine. Try again shortly.",
    }.get(status, "")


_TOO_LONG = re.compile(r"context[_ ](?:length|size|window)|prompt is (?:too long|longer than)|input token count .*exceeds|maximum context")


_TOO_MUCH_AT_ONCE = re.compile(r"request too large.*?per min.*?limit:? ?([\d,]+).*?requested:? ?([\d,]+)", re.IGNORECASE | re.DOTALL)
_PER_DAY = re.compile(r"per day|\((?:tpd|rpd)\)|perday", re.IGNORECASE)


def _out_of_limits(who: str, code: int, said: str) -> str:
    """What a limit that waiting a moment doesn't lift means; "" for the others."""
    if code in (413, 429) and (big := _TOO_MUCH_AT_ONCE.search(said)):
        limit, needs = (f"{int(n.replace(',', '')):,}" for n in big.groups())
        return (f"{who} lets this key send {limit} tokens a minute, and this question alone needs {needs}: waiting doesn't help. Start a new "
                "conversation if this one is long, add another model with `sniffdog setup`, or take a larger plan there.")
    if code == 429 and _PER_DAY.search(said):
        when = re.search(r"(?:try again|retry) in ((?:[\d.]+[hms])+)", said)
        return (f"{who}'s limit for one day is reached" + (f" (it says: try again in {when[1]})" if when else "")
                + ". Until then another model works: add one with `sniffdog setup`.")
    return ""


def _status_of(code: int, said: str = "") -> str:
    """What an answer means. The code alone is not enough: "no credit" is a 400 at Anthropic and a 429 at OpenAI, and a wrong
    key is a 400 at Google."""
    said = said.lower()
    if code < 300:
        return "ok"
    if code == 402 or "insufficient_quota" in said or "credit balance is too low" in said or "insufficient credit" in said:
        return "no_credit"
    if code == 401 or "api key not valid" in said or "api_key_invalid" in said:
        return "invalid_key"
    if "does not support tools" in said or "tool use is not supported" in said or "no endpoints found that support tool use" in said:
        return "no_tools"
    if code in (400, 413, 422) and _TOO_LONG.search(said):
        return "too_long"
    if code == 404 or "model_not_found" in said:
        return "no_model"
    return {403: "no_access", 429: "rate_limited"}.get(code, "outage" if code >= 500 else "error")


def _requests(provider: str, key: str, model: str):
    """(list-models request, one-token generation request) for a provider."""
    if provider == "anthropic":
        h = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        return (("GET", "https://api.anthropic.com/v1/models", h, None),
                ("POST", "https://api.anthropic.com/v1/messages", h,
                 {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]}))
    if provider == "google":
        base = "https://generativelanguage.googleapis.com/v1beta"
        return (("GET", f"{base}/models?key={key}", {}, None),
                ("POST", f"{base}/models/{model}:generateContent?key={key}", {"content-type": "application/json"},
                 {"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 1}}))
    base = OPENAI_STYLE_BASE[provider]
    h = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
    models_url = "https://opencode.ai/inference/v1/models" if provider == "opencode" else f"{base}/models"
    if provider == "opencode" and model.startswith("claude-"):
        gen = ("POST", "https://opencode.ai/inference/anthropic/v1/messages", {**h, "x-api-key": key,
                                                                                "anthropic-version": "2023-06-01"},
               {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
    else:
        gen = ("POST", f"{base}/chat/completions", h,
               {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
    return ("GET", models_url, h, None), gen


def check_key(provider: str, key: str, *, model: str | None = None, http: httpx.Client | None = None) -> KeyCheck:
    """List models (does the key work?), then one 1-token call with the model (credit, access)."""
    model = model or PROVIDERS[provider].default_model
    client = http or httpx.Client(timeout=20, verify=trusted())
    listing, generate = _requests(provider, key, model)
    try:
        method, url, headers, body = listing
        r = client.request(method, url, headers=headers, json=body)
        status = _status_of(r.status_code, r.text)
        if status != "ok":
            return KeyCheck(False, status, _error_text(r), advice=_advice(provider, status, model))
        try:
            data = r.json()
            count = len(data.get("data") or data.get("models") or [])
        except ValueError:
            count = 0
        method, url, headers, body = generate
        g = client.request(method, url, headers=headers, json=body)
        status = _status_of(g.status_code, g.text)
        if status != "ok":
            return KeyCheck(False, status, _error_text(g), models=count, advice=_advice(provider, status, model))
        return KeyCheck(True, "ok", f"{model} answered", models=count)
    except httpx.HTTPError as exc:
        status = "certificate" if _untrusted(exc) else "network"
        return KeyCheck(False, status, type(exc).__name__, advice=_advice(provider, status, model))
    finally:
        if http is None:
            client.close()


def _error_text(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        msg = err.get("message") if isinstance(err, dict) else (err or body.get("message"))
        return f"HTTP {r.status_code}: {str(msg)[:160]}"
    except ValueError:
        return f"HTTP {r.status_code}"


# ── failing over ────────────────────────────────────────────────────────────

BEHIND_A_PROXY = ("The connection was signed with a certificate this machine's Python does not know. That is usual behind a "
                  "company's proxy: set SSL_CERT_FILE to the file with the company's certificate (ask your IT), then try again.")


def _chain_of(exc: BaseException | None) -> list[BaseException]:
    out: list[BaseException] = []
    while exc is not None and exc not in out:
        out.append(exc)
        exc = exc.__cause__ or exc.__context__
    return out


def _untrusted(exc: BaseException) -> bool:
    return any(isinstance(e, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e) for e in _chain_of(exc))


def _code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return code if isinstance(code, int) else None


def _unreachable(exc: BaseException) -> bool:
    return any(isinstance(e, (httpx.ConnectError, httpx.TimeoutException)) or type(e).__name__ in (
        "APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout", "ConnectTimeout", "ProxyError") for e in _chain_of(exc))


def _all_said(exc: BaseException) -> str:
    """Everything a provider's error carries. Newer clients print only its sentence, and leave out what it is called."""
    return " ".join(f"{e} {getattr(e, 'code', None) or ''} {getattr(e, 'type', None) or ''}" for e in _chain_of(exc))


def provider_failure(exc: BaseException) -> tuple[str, bool] | None:
    """(reason, sticky) when another provider could succeed where this one failed; None otherwise.

    Sticky failures (bad key, no credit, no access) skip the provider for the rest of the session.
    A bad request is the request's fault, not the provider's, so it is never hidden by switching.
    """
    code = _code(exc)
    if code is not None:
        return {"invalid_key": ("invalid key", True), "no_credit": ("no credit", True), "no_access": ("no access", True),
                "no_tools": ("can't use tools", True), "rate_limited": ("rate limited", False),
                "outage": (f"provider error {code}", False)}.get(_status_of(code, _all_said(exc)))
    return ("unreachable", False) if _unreachable(exc) else None


def _host(exc: BaseException) -> str:
    for e in _chain_of(exc):
        try:
            return e.request.url.host  # httpx, and the clients built on it
        except (AttributeError, RuntimeError):
            continue
    return ""


def _provider_at(host: str) -> str:
    """Whose model it was, to name them; "The model provider" when that is not known."""
    homes = {"anthropic.com": "Anthropic", "openai.com": "OpenAI", "groq.com": "Groq", "googleapis.com": "Google",
             "openrouter.ai": "OpenRouter", "opencode.ai": "OpenCode Zen"}
    return next((name for home, name in homes.items() if host == home or host.endswith("." + home)), "The model provider")


def _message(exc: BaseException) -> str:
    """What the provider said, without the wrapping; else the text of the error."""
    body = getattr(exc, "body", None)
    body = body[0] if isinstance(body, list) and body else body
    err = body.get("error", body) if isinstance(body, dict) else None
    said = err.get("message") if isinstance(err, dict) else err
    return re.sub(r"\s+", " ", str(said or exc)).strip().rstrip(".")[:200]


# Ollama gives a model room for 4,000 tokens on a graphics card with less than 24 GB, and Sniffdog's instructions alone fill that
MORE_ROOM = ("Give it room for 32,000 tokens or more: `OLLAMA_CONTEXT_LENGTH=32000 ollama serve`, `-c 32000` for llama.cpp, or the context "
             "length in LM Studio's and Jan's settings.")


class NoAnswer(RuntimeError):
    """The model ended its turn without an answer, or with half of one. The text says why, for a person."""


def unfinished(message, spoke: bool, spec: str = "") -> str:
    """Why the last message of a turn is no complete answer, or "". ``spoke``: it had said something earlier in this turn. ``spec``: the
    model."""
    meta = getattr(message, "response_metadata", None) or {}
    ended = str(meta.get("stop_reason") or meta.get("finish_reason") or (meta.get("incomplete_details") or {}).get("reason") or "").lower()
    said = bool(str(getattr(message, "text", "") or "").strip())
    if (getattr(message, "additional_kwargs", None) or {}).get("refusal"):  # OpenAI says it beside the empty answer
        ended = "refusal"
    if ended in ("refusal", "content_filter"):
        return ("The model declined to answer: its provider's safety rules stopped it. Ask in other words, or ask another model: "
                "sniffdog chat --model <provider>:<model>")
    if ended in ("max_tokens", "length", "max_output_tokens") and spec.startswith("local:"):
        return (f"{spec.partition(':')[2]} was stopped after {LOCAL_ANSWER:,} tokens" + ("" if said else " without an answer")
                + ": a small model can go round in circles. Ask again in other words, turn its thinking off (/thinking), or choose another model: "
                  "sniffdog connect")
    if ended in ("max_tokens", "length", "max_output_tokens"):
        return ("The answer is cut off: it was longer than this model may write at once." if said else
                "The model used up its room for thinking before it had an answer.") + " Ask for one part of it, or choose less effort: /thinking"
    return "" if said or spoke else "The model ended without an answer. Ask again, or in other words."


def explain_failure(exc: BaseException) -> str:
    """A failed model call as one or two sentences a person can act on, with what the provider said."""
    if isinstance(exc, NoAnswer):
        return str(exc)
    code, host, said = _code(exc), _host(exc), _message(exc)
    here = host in ("127.0.0.1", "localhost", "::1")
    who = "The model on this machine" if here else _provider_at(host)
    if _untrusted(exc):
        return BEHIND_A_PROXY
    if silent := next((e for e in _chain_of(exc) if type(e).__name__ == "StreamChunkTimeoutError"), None):
        waited = max(1, round((getattr(silent, "timeout_s", 0) or 120) / 60))
        return (f"{getattr(silent, 'model_name', None) or who} sent nothing for {waited} minute{'' if waited == 1 else 's'}, so this was stopped. It may be "
                "overloaded: ask again in a moment, or ask another model: sniffdog chat --model <provider>:<model>")
    if code is None and _unreachable(exc):
        if here:
            return ("The model on this machine does not answer. Start its server again (for Ollama: `ollama serve`), or choose "
                    "another model with `sniffdog connect`.")
        return f"Couldn't reach {'the model provider' if who.startswith('The') else who}. Check your connection or proxy, then ask again."
    if code and (full := _out_of_limits(who, code, _all_said(exc))):
        return full
    what = {
        "invalid_key": f"{who} rejected the API key. " + next((_another_key(p) for p in PROVIDERS.values() if p.name.split(" (")[0] == who and p.variable()),
                                                              "Run `sniffdog setup` to replace it."),
        "no_credit": f"{who} says this account has no credit. Add credit there, or add another provider with `sniffdog setup`.",
        "no_access": f"{who} says this API key can't use that model. Pick another with `sniffdog setup --provider <name> "
                     "--model <model>`.",
        "no_model": f"{who} doesn't know that model. Pick another with `sniffdog setup --provider <name> --model <model>`.",
        "no_tools": "This model can't use tools, which Sniffdog needs to look at your cluster. Pick another with `sniffdog "
                    "connect` or `sniffdog setup`.",
        "too_long": f"The model has too little room for this. {MORE_ROOM}" if here else
                    "This conversation has grown longer than the model can read. Leave it and start a new one: what was found and tested is kept.",
        "rate_limited": f"{who} is rate limiting this key. Wait a moment, or add a fallback with `sniffdog setup`.",
        "outage": f"{who} had an error ({code}). Try again; a fallback (`sniffdog setup`) covers outages.",
    }.get(_status_of(code, _all_said(exc))) if code else None
    if what is None:
        from .unexpected import on_this_machine

        return on_this_machine(exc) or f"That didn't work: {said or type(exc).__name__}"
    return f"{what} (It said: {said})" if said else what


def fallback_middleware(primary_spec: str, fallbacks: list[tuple[str, object]], on_switch=None):
    """Try the primary model, then each fallback, on provider failures; announce each switch once."""
    from langchain.agents.middleware import AgentMiddleware

    class FallbackModels(AgentMiddleware):
        def __init__(self) -> None:
            super().__init__()
            self.dead: dict[str, str] = {}
            self.announced: str | None = None

        def _candidates(self):
            return [(primary_spec, None), *fallbacks]

        def _note(self, used: str, reason: str | None) -> None:
            if used != primary_spec and used != self.announced and on_switch:
                on_switch(primary_spec, used, reason or self.dead.get(primary_spec, "unavailable"))
            self.announced = used if used != primary_spec else None

        def _plan(self):
            live = [(s, m) for s, m in self._candidates() if s not in self.dead]
            return live or self._candidates()[-1:]  # everything is dead: let the last one raise

        def wrap_model_call(self, request, handler):
            reason, last_exc = None, None
            plan = self._plan()
            for i, (spec, model) in enumerate(plan):
                try:
                    out = handler(request if model is None else request.override(model=model))
                    self._note(spec, reason)
                    return out
                except Exception as exc:  # noqa: BLE001 - classified below
                    failure = provider_failure(exc)
                    if failure is None or i == len(plan) - 1:
                        raise
                    reason, sticky = failure
                    if sticky:
                        self.dead[spec] = reason
                    last_exc = exc
            raise last_exc  # pragma: no cover - the loop always returns or raises

        async def awrap_model_call(self, request, handler):
            reason = None
            plan = self._plan()
            for i, (spec, model) in enumerate(plan):
                try:
                    out = await handler(request if model is None else request.override(model=model))
                    self._note(spec, reason)
                    return out
                except Exception as exc:  # noqa: BLE001 - classified below
                    failure = provider_failure(exc)
                    if failure is None or i == len(plan) - 1:
                        raise
                    reason, sticky = failure
                    if sticky:
                        self.dead[spec] = reason
            raise RuntimeError("no model available")  # pragma: no cover

    return FallbackModels()


# ── building models ─────────────────────────────────────────────────────────

def build_model(spec: str, *, keys: KeyStore | None = None):
    """A chat model for ``provider:model``, with its key from the environment, keychain or key file."""
    from .backends import CLIError

    provider, _, name = spec.partition(":")
    if provider == "local":
        # a model on this machine (Ollama, llama.cpp's server, vLLM...): its OpenAI-compatible API, no key, nothing
        # leaves the machine. SNIFFDOG_LOCAL_URL points elsewhere; temperature 0 keeps tool calls steady.
        from langchain_openai import ChatOpenAI

        found, url = find_local(), local_url()
        model = name or (found[1] if found else "bloodhound")
        # A bloodhound model answers directly. Ollama turns thinking on unless told not to, and then files the whole
        # answer as thinking, which nobody sees. mistral.rs and other people's models keep their own defaults.
        quiet = "bloodhound" in model.lower() and url.rstrip("/") != LOCAL_SERVERS[0][1]
        from . import thinking

        chosen = thinking.plan(f"local:{model}", *thinking.choice(os.environ, LLMConfig.load())).kwargs
        return ChatOpenAI(model=model, api_key="local", base_url=url,
                          temperature=0, timeout=LOCAL_SECONDS, max_retries=0,  # a failure hands over to the fallback
                          stream_usage=True, max_tokens=LOCAL_ANSWER, extra_body={"max_tokens": LOCAL_ANSWER},  # under its new name and its old one
                          **({"reasoning_effort": "none"} if quiet else chosen))
    if provider not in PROVIDERS:  # ollama:..., or anything LangChain knows by itself
        from langchain.chat_models import init_chat_model

        return init_chat_model(spec)
    if not name:
        raise CLIError(f"'{spec}' names no model; use {provider}:{PROVIDERS[provider].default_model}")
    key = (keys or KeyStore()).get(provider)
    if not key:
        raise CLIError(f"no {PROVIDERS[provider].name} key. Run `sniffdog setup` (or set {PROVIDERS[provider].env}).")
    if provider == "anthropic" or (provider == "opencode" and name.startswith("claude-")):
        from langchain_anthropic import ChatAnthropic

        # Thinking blocks are signed against the exact message prefix; the approval middleware rewrites that
        # prefix, so a replayed block is rejected (400) right after the human approves. Off unless asked for.
        # The person's thinking and effort choice, as this model accepts it (sniffdog/thinking.py). Off by default:
        # the approval step rewrites the history a thinking block is bound to; models that always think get
        # block_binding drop_block where they support it, so that rewrite doesn't fail the next request.
        from . import thinking

        cfg = LLMConfig.load()
        params = {"max_tokens": 4096, "timeout": 90,
                  **thinking.plan(spec, *thinking.choice(os.environ, cfg)).kwargs}
        base = {"base_url": "https://opencode.ai/inference/anthropic"} if provider == "opencode" else {}
        if "max_tokens" in params and params["max_tokens"] > 4096:
            params["timeout"] = 300  # a model that thinks can take minutes on a hard step
        return ChatAnthropic(model=name, api_key=key, max_retries=3, **base, **params)
    from langchain_openai import ChatOpenAI

    logging.getLogger("langchain_openai").setLevel(logging.ERROR)  # its warnings would stand in the middle of a chat, which says it in a sentence
    base_url = ("https://generativelanguage.googleapis.com/v1beta/openai/" if provider == "google"
                else OPENAI_STYLE_BASE[provider])
    from . import thinking

    cfg = LLMConfig.load()
    extra = thinking.plan(spec, *thinking.choice(os.environ, cfg)).kwargs
    # stream_usage: the library asks for the count of a stream only at the address it knows by itself, and without it a chat costs "nothing"
    return (_gemini() if provider == "google" else ChatOpenAI)(model=name, api_key=key, base_url=base_url, max_retries=3, timeout=60, stream_usage=True, **extra)


_SIGNED = "google_signatures"  # in a message: what came with each of its tool calls, by the id of the call
_UNSIGNED = {"google": {"thought_signature": "skip_thought_signature_validator"}}  # Google's own word for a call that another model made


@functools.lru_cache(maxsize=1)
def _gemini():
    """Gemini at its OpenAI-style address. Since version 3 it signs the first call of each step, and answers the next question with a 400
    unless that signature comes back with the call (aistudio.google.com/docs, "Thought signatures"). The library drops what it doesn't
    know, so every look at the cluster ended there."""
    from langchain_openai import ChatOpenAI

    def keep(message, calls) -> None:
        found = {c["id"]: c["extra_content"] for c in calls or [] if isinstance(c, dict) and c.get("id") and c.get("extra_content")}
        if found:
            message.additional_kwargs[_SIGNED] = found

    class Gemini(ChatOpenAI):
        def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
            made = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
            for choice in (chunk.get("choices") or [])[:1] if made is not None else ():
                keep(made.message, (choice.get("delta") or {}).get("tool_calls"))
            return made

        def _create_chat_result(self, response, generation_info=None):
            result = super()._create_chat_result(response, generation_info)
            said = response if isinstance(response, dict) else response.model_dump(warnings=False)
            for made, choice in zip(result.generations, said.get("choices") or []):
                keep(made.message, (choice.get("message") or {}).get("tool_calls"))
            return result

        def _get_request_payload(self, input_, *, stop=None, **kwargs):
            payload = super()._get_request_payload(input_, stop=stop, **kwargs)
            name = self.model_name.removeprefix("models/")
            if not name.startswith("gemini") or re.match(r"gemini-[12]\b", name):
                return payload  # older ones and other families don't ask for it
            signed = {}
            for m in self._convert_input(input_).to_messages():
                signed.update(m.additional_kwargs.get(_SIGNED) or {})
            for m in payload.get("messages") or []:
                for i, call in enumerate(m.get("tool_calls") or []):
                    if call.get("id") in signed or not i:  # of several calls at once only the first is signed
                        call["extra_content"] = signed.get(call.get("id")) or _UNSIGNED
            return payload

    return Gemini


@dataclass
class Chain:
    primary_spec: str
    primary: object
    fallbacks: list[tuple[str, object]]
    skipped: list[str]
    notes: list[str] = field(default_factory=list)  # why the order differs from the configured one

    @property
    def specs(self) -> list[str]:
        return [self.primary_spec, *(s for s, _ in self.fallbacks)]


def plan_chain(specs: list[str], *, keys: KeyStore | None = None) -> tuple[list[str], list[str], list[str]]:
    """(usable specs, skipped, errors) without importing a model library: does each model have what it needs?

    The chat checks this before it opens, so a missing key is said at once and not after the first question."""
    keys = keys or KeyStore()
    usable, skipped, errors = [], [], []
    for spec in specs:
        provider, _, name = spec.partition(":")
        problem = None
        if provider in PROVIDERS and not name:
            problem = f"'{spec}' names no model; use {provider}:{PROVIDERS[provider].default_model}"
        elif provider in PROVIDERS and not keys.get(provider):
            problem = f"no {PROVIDERS[provider].name} key. Run `sniffdog setup` (or set {PROVIDERS[provider].env})."
        if problem:
            skipped.append(f"{spec} (no key)" if "key" in problem else f"{spec} ({problem})")
            errors.append(problem)
        else:
            usable.append(spec)
    return usable, skipped, errors


def make_chain(specs: list[str], *, keys: KeyStore | None = None, warm: bool = False) -> Chain:
    """Models for the chain, in order. Entries whose key is missing are skipped (and listed), not fatal. ``warm``: somebody is about to
    ask, so a model on this machine that would answer first is loaded now, and how much it reads is known before the question."""
    from .backends import CLIError

    if not specs:
        raise NoModel("no model configured. Run `sniffdog setup` and paste an API key (it takes a minute), "
                      "or set SNIFFDOG_AGENT_MODEL=provider:model.")
    keys = keys or KeyStore()
    built, skipped, errors, unfit = [], [], [], []
    for spec in specs:
        try:
            if why := too_little_room(spec, load=warm and not built):
                unfit.append(why)
                raise CLIError(why)
            built.append((spec, build_model(spec, keys=keys)))
        except CLIError as exc:
            skipped.append(f"{spec} (no key)" if " key" in str(exc) else f"{spec} ({exc})")
            errors.append(str(exc))
    if not built:
        raise CLIError(errors[0] if len(errors) == 1 else "none of the configured models can be used: "
                       + "; ".join(errors))
    (primary_spec, primary), *fallbacks = built
    from .toolcheck import order

    fallbacks, notes = order(fallbacks)  # measured tool-call reliability (toolcheck.py)
    return Chain(primary_spec, primary, fallbacks, skipped, [*(f"Not used: {why}" for why in unfit), *notes])


def make_meter(cfg: LLMConfig | None = None):
    """A cost meter with the saved budget and any prices you set."""
    from .cost import CostMeter, Price

    cfg = cfg or LLMConfig.load()
    return CostMeter(budget_usd=cfg.budget_usd,
                     overrides={m: Price(float(v[0]), float(v[1])) for m, v in cfg.prices.items()})
