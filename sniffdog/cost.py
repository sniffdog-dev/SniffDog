"""What the agent's model calls cost, and a per-session budget that stops a runaway loop.

Prices are USD per million tokens. The built-in table only holds prices read from the provider's own pricing page (with the date
checked); a model on this machine costs nothing; anything else counts tokens and says the cost is unknown until you set a price
(`sniffdog setup --price <model>=<input>,<output>`), e.g. 0,0 for a free tier. A budget can't stop a model whose price nobody knows,
and says so (``CostMeter.gap``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PRICES_SOURCE = ("https://platform.claude.com/docs/en/about-claude/pricing", "https://developers.openai.com/api/docs/pricing",
                 "https://aistudio.google.com/docs/pricing", "https://console.groq.com/docs/models")
PRICES_CHECKED = "2026-12-24"


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_write: float | None = None  # 5-minute cache write; defaults to input
    cache_read: float | None = None  # cache hit; defaults to input
    long_over: int | None = None  # prompts above this many input tokens use `long`
    long: "Price | None" = None
    free_tier: bool = False  # its provider has one, and nobody can see from here whether this key is on it


def _claude(input: float, output: float, cache_read: float) -> Price:
    return Price(input, output, input * 1.25, cache_read)


def _openai(input: float, cached: float, output: float) -> Price:
    """The prices up to 272,000 tokens; above it is twice the input and one and a half times the output."""
    return Price(input, output, None, cached, long_over=272_000, long=Price(input * 2, output * 1.5, None, cached * 2))


PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(0.10, 0.50, 0.125, 0.01, long_over=100_000, long=Price(0.50, 2.50, 0.625, 0.05)),
    "claude-sonnet-5-6": _claude(2.0, 10.0, 0.10),
    "claude-sonnet-5-5": _claude(2.0, 10.0, 0.10),
    "claude-sonnet-5": _claude(2.0, 10.0, 0.20),
    "claude-sonnet-4-6": _claude(3.0, 15.0, 0.30),
    "claude-opus-5-6": _claude(4.0, 20.0, 0.20),
    "claude-opus-5-5": _claude(4.0, 20.0, 0.20),
    "claude-opus-5": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-8": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-7": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-6": _claude(5.0, 25.0, 0.50),
    "claude-opus-4-5": _claude(5.0, 25.0, 0.50),
    "claude-fable-5-2": _claude(8.0, 40.0, 0.20),
    "claude-fable-5-1": _claude(10.0, 50.0, 0.25),
    "claude-fable-5": _claude(10.0, 50.0, 1.0),
    "claude-haiku-4-5": _claude(1.0, 5.0, 0.10),
    "gpt-5.4-mini": Price(0.75, 4.50, None, 0.075),
    "gpt-5.4": _openai(2.50, 0.25, 15.0),
    "gpt-5.5": _openai(5.0, 0.50, 30.0),
    "gpt-5.6-sol": _openai(5.0, 0.50, 30.0),
    "gpt-5.6-terra": _openai(2.0, 0.20, 12.0),
    "gpt-5.6-luna": _openai(0.20, 0.02, 1.20),
    "gpt-6-luna": _openai(0.10, 0.01, 0.50),
    "gpt-6.1-terra": _openai(1.0, 0.05, 5.0),
    "gpt-6.2-sol": _openai(2.0, 0.10, 10.0),
    "gpt-6.3-astra": _openai(8.0, 0.40, 40.0),
    "gemini-3.5-flash-lite": Price(0.30, 2.50, None, 0.03, free_tier=True),
    "gemini-3.6-flash": Price(1.50, 7.50, None, 0.15, free_tier=True),  # half of it until 31 December 2026
    "gemini-3.8-flash": Price(1.50, 7.50, None, 0.15, free_tier=True),  # half of it until 31 December 2026
    "gemini-4-hydrogen": Price(1.50, 7.50, 1.875, 0.075, free_tier=True),
    "gemini-4-neon": Price(3.0, 15.0, 3.75, 0.15),
    # the same model costs something else at every provider that serves it
    "groq:openai/gpt-oss-120b": Price(0.33, 0.71, None, 0.17, free_tier=True),
    "groq:openai/gpt-oss-20b": Price(0.17, 0.36, free_tier=True),
}
ON_THIS_MACHINE = Price(0.0, 0.0)


class BudgetExceeded(RuntimeError):
    """The session's budget is spent; the agent stops before the next model call."""


def _model_name(spec: str) -> str:
    """'anthropic:claude-haiku-5-5' -> 'claude-haiku-5-5'; a bare model name is returned as is, without the date of its snapshot
    ('gpt-5.4-mini-2026-03-17') and without Google's folder ('models/gemini-3.5-flash-lite')."""
    provider, sep, name = spec.partition(":")
    name = name if sep and provider in ("anthropic", "groq", "openai", "google", "openrouter", "opencode", "local") else spec
    return re.sub(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$", "", name.removeprefix("models/"))


@dataclass
class CostMeter:
    budget_usd: float | None = None
    overrides: dict[str, Price] = field(default_factory=dict)
    chain: list[str] = field(default_factory=list)  # the models that may answer, as provider:model: it says whose price counts
    unknown: Price | None = None  # what is counted for a model whose price nobody knows; None: nothing, and it is said
    usd: float = 0.0
    tokens: int = 0
    calls: int = 0
    unpriced: set[str] = field(default_factory=set)
    free_tier: bool = False  # some of it may have cost nothing

    def _spec(self, model: str) -> str:
        """The entry of the chain that a name in an answer belongs to: some servers answer with a name of their own."""
        if model in self.chain:
            return model
        return next((s for s in self.chain if _model_name(s) == _model_name(model)), self.chain[0] if len(self.chain) == 1 else "")

    def price_of(self, model: str) -> Price | None:
        spec = self._spec(model)
        name = _model_name(spec or model)
        mine = next((self.overrides[k] for k in (model, spec, name, _model_name(model)) if k in self.overrides), None)
        if mine is not None:
            return mine
        return ON_THIS_MACHINE if spec.startswith("local:") else PRICES.get(spec) or PRICES.get(name) or self.unknown

    def add(self, model: str, usage: dict | None) -> float | None:
        """Record one model call; returns its cost in USD, or None when the model has no known price."""
        usage = usage or {}
        inp, out = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
        details = usage.get("input_token_details") or {}
        read, write = int(details.get("cache_read") or 0), int(details.get("cache_creation") or 0)
        self.calls += 1
        self.tokens += inp + out
        price = self.price_of(model)
        if price is None:
            self.unpriced.add(_model_name(model))
            return None
        self.free_tier = self.free_tier or price.free_tier
        if price.long is not None and price.long_over is not None and inp > price.long_over:
            price = price.long
        fresh = max(0, inp - read - write)
        cost = (fresh * price.input + write * (price.cache_write if price.cache_write is not None else price.input)
                + read * (price.cache_read if price.cache_read is not None else price.input)
                + out * price.output) / 1e6
        self.usd += cost
        return cost

    def over(self) -> bool:
        return self.budget_usd is not None and self.usd >= self.budget_usd

    def check(self) -> None:
        if self.over():
            raise BudgetExceeded(
                f"this session reached its budget of ${self.budget_usd:.4f} (spent ${self.usd:.4f}). Raise it with "
                "`sniffdog setup --budget <usd>`, or start a new session.")

    def gap(self) -> str:
        """What the budget can't stop, and how it could; "" when it holds for every model."""
        unknown = [_model_name(s) for s in self.chain if self.price_of(s) is None] if self.budget_usd else []
        if not unknown:
            return ""
        return (f"Your budget of ${self.budget_usd:.2f} can't stop {' or '.join(unknown)}: what it costs isn't known here. Set its price: "
                f"sniffdog setup --price {unknown[0]}=INPUT,OUTPUT (USD per 1M tokens)")

    def said(self, tokens: int, usd: float) -> str:
        """So many tokens and dollars in words."""
        size = f"{tokens / 1000:.1f}k tokens" if tokens >= 1000 else f"{tokens} tokens"
        if usd:
            return f"{size} · {'up to ' if self.free_tier else ''}${usd:.4f}"
        if self.unpriced:
            return f"{size} · cost unknown"
        return f"{size} · free, on this machine" if self.chain and all(s.startswith("local:") for s in self.chain) else f"{size} · $0"

    def summary(self) -> str:
        names = ", ".join(sorted(self.unpriced))
        return self.said(self.tokens, self.usd) + ((f" + unpriced {names}" if self.usd else f" for {names}") if names else "")


def cost_middleware(meter: CostMeter):
    """Check the budget before every model call and record what each call used."""
    from langchain.agents.middleware import AgentMiddleware

    def record(request, response) -> None:
        msgs = getattr(response, "result", None) or []
        msg = msgs[-1] if isinstance(msgs, list) and msgs else response
        meta = getattr(msg, "response_metadata", None) or {}
        model = meta.get("model_name") or meta.get("model") or getattr(request.model, "model_name", None) \
            or getattr(request.model, "model", "") or "unknown"
        meter.add(str(model), getattr(msg, "usage_metadata", None))

    class Metered(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            meter.check()
            response = handler(request)
            record(request, response)
            return response

        async def awrap_model_call(self, request, handler):
            meter.check()
            response = await handler(request)
            record(request, response)
            return response

    return Metered()
