"""How hard the model thinks: one choice for the whole chain, mapped to what each provider and model accepts.

The person chooses a thinking mode (off, between steps, adaptive) and an effort (default, low .. max). Each model
gets the nearest settings it is documented to accept, and `plan(...).says` tells the person what that model will
actually do. A value a model is documented to refuse is never sent; an unknown model gets no parameters at all.

Sources (read 2026-12-13): Anthropic, "Thinking" (per-model table of thinking values) and "Fix a thinking block
bound to a different conversation" (block_binding, beta thinking-binding-controls-2026-08-01).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

MODES = {"off": "Off", "between": "Between steps", "adaptive": "Adaptive"}
EFFORTS = {"default": "Default", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high",
           "max": "Max"}
MODE_HELP = {"off": "fastest and cheapest", "between": "thinks only between tool calls",
             "adaptive": "the model decides when to think"}
_ALIASES = {"on": "adaptive", "disabled": "off", "none": "off", "between_tools": "between"}

BINDING_BETA = "thinking-binding-controls-2026-08-01"
_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class Plan:
    kwargs: dict = field(default_factory=dict)  # passed to the chat model's constructor
    says: str = ""  # what this model does with the choice, in the person's words


def choice(env: Mapping[str, str], cfg) -> tuple[str, str]:
    """(thinking, effort): the environment overrides the saved choice; a value that means nothing is ignored."""
    thinking = mode(env.get("SNIFFDOG_AGENT_THINKING", "")) or mode(getattr(cfg, "thinking", "")) or "off"
    effort = effort_level(env.get("SNIFFDOG_AGENT_EFFORT", "")) or effort_level(getattr(cfg, "effort", "")) or "default"
    return thinking, effort


def mode(v: str) -> str | None:
    """A thinking mode from what a person typed ("on" means adaptive), or None when it names none."""
    v = (v or "").strip().lower()
    v = _ALIASES.get(v, v)
    return v if v in MODES else None


def effort_level(v: str) -> str | None:
    v = (v or "").strip().lower()
    return v if v in EFFORTS else None


CHOICES = f"thinking: {', '.join(MODES)}; effort: {', '.join(EFFORTS)}"


def from_words(words: str) -> tuple[str | None, str | None, str | None]:
    """(mode, effort, problem) from "adaptive high", "between" or "max": either part may be left out."""
    m = e = None
    for w in words.split():
        if mode(w):
            m = mode(w)
        elif effort_level(w):
            e = effort_level(w)
        else:
            return None, None, f"'{w}' is not a choice ({CHOICES})"
    return m, e, None


def describe(chain: list[str], thinking: str, effort: str) -> list[str]:
    """One line per model in the chain: what it will actually do with the choice."""
    return [plan(spec, thinking, effort).says for spec in chain]


def plan(spec: str, thinking: str, effort: str) -> Plan:
    provider, _, name = spec.partition(":")
    if provider == "anthropic" or (provider == "opencode" and name.startswith("claude-")):
        return _claude(name, thinking, effort)
    return Plan(says=f"{spec}: no thinking settings known for this model; it runs with its provider's defaults")


# ── Claude ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _ClaudeModel:
    off: str | None  # the lowest thinking value it accepts: "disabled", "between_tools", or None (always thinks)
    adaptive: bool = True  # accepts {"type": "adaptive"}; False: extended thinking (enabled + budget) instead
    binding: bool = False  # accepts block_binding (drop thinking bound to a rewritten history)
    off_max_effort: str | None = None  # with thinking off, effort above this is refused


# Longest prefix first: "claude-sonnet-5-5" must win over "claude-sonnet-5".
_CLAUDE: list[tuple[str, _ClaudeModel]] = [
    ("claude-opus-5-5", _ClaudeModel(off=None, binding=True)),
    ("claude-sonnet-5-5", _ClaudeModel(off="between_tools", binding=True, off_max_effort="high")),
    ("claude-haiku-5-5", _ClaudeModel(off="disabled", binding=True, off_max_effort="high")),
    ("claude-fable-5-2", _ClaudeModel(off=None, binding=True)),
    ("claude-mythos-5-2", _ClaudeModel(off=None, binding=True)),
    ("claude-fable-5-1", _ClaudeModel(off=None, binding=True)),
    ("claude-mythos-5-1", _ClaudeModel(off=None, binding=True)),
    ("claude-fable-5", _ClaudeModel(off=None)),
    ("claude-mythos-5", _ClaudeModel(off=None)),
    ("claude-mythos-preview", _ClaudeModel(off=None)),
    ("claude-opus-5", _ClaudeModel(off="disabled", off_max_effort="high")),
    ("claude-sonnet-5", _ClaudeModel(off="disabled")),
    ("claude-opus-4-8", _ClaudeModel(off="disabled")),
    ("claude-opus-4-7", _ClaudeModel(off="disabled")),
    ("claude-opus-4-6", _ClaudeModel(off="disabled")),
    ("claude-sonnet-4-6", _ClaudeModel(off="disabled")),
    ("claude-opus-4-5", _ClaudeModel(off="disabled", adaptive=False)),
    ("claude-sonnet-4-5", _ClaudeModel(off="disabled", adaptive=False)),
    ("claude-haiku-4-5", _ClaudeModel(off="disabled", adaptive=False)),
]
_EXTENDED_BUDGET = 2048  # below the 4096 max_tokens the agent's Claude models are built with


def _claude_model(name: str) -> _ClaudeModel | None:
    return next((m for prefix, m in _CLAUDE if name.startswith(prefix)), None)


def _claude(name: str, thinking: str, effort: str) -> Plan:
    m = _claude_model(name)
    if m is None:
        return Plan(says=f"{name}: unknown Claude model; no thinking settings sent (the API's defaults apply)")
    kwargs: dict = {}
    if thinking == "adaptive" or m.off is None:
        if m.adaptive:
            kwargs["thinking"] = {"type": "adaptive", **({"block_binding": {"prefix_mismatch_behavior": "drop_block"}}
                                                        if m.binding else {})}
            if m.binding:
                kwargs["betas"] = [BINDING_BETA]
            says = "adaptive thinking" if thinking == "adaptive" else "always thinks: adaptive thinking"
        else:
            kwargs["thinking"] = {"type": "enabled", "budget_tokens": _EXTENDED_BUDGET}
            says = f"no adaptive thinking: extended thinking, up to {_EXTENDED_BUDGET} tokens"
    elif thinking == "between" and m.off == "between_tools":
        kwargs["thinking"] = {"type": "between_tools"}
        says = "thinks between steps"
    else:
        kwargs["thinking"] = {"type": m.off}
        if m.off == "between_tools":
            says = "can't turn thinking fully off: thinks between steps"
        elif thinking == "between":
            says = "no between-steps mode: thinking off"
        else:
            says = "thinking off"
    if effort != "default":
        lowest_thinking = kwargs["thinking"]["type"] in ("disabled", "between_tools")
        if lowest_thinking and m.off_max_effort and _rank(effort) > _rank(m.off_max_effort):
            says += f", {EFFORTS[m.off_max_effort].lower()} effort (the most it allows with thinking off)"
            effort = m.off_max_effort
        else:
            says += f", {EFFORTS[effort].lower()} effort"
        kwargs["effort"] = effort
    return Plan(kwargs=kwargs, says=f"{name}: {says}")


def _rank(effort: str) -> int:
    return _EFFORT_ORDER.index(effort)
