"""How hard the model thinks: one choice for the whole chain, mapped to what each provider and model accepts.

The person chooses a thinking mode (off, between steps, adaptive) and an effort (default, low .. max). Each model
gets the nearest settings it is documented to accept, and `plan(...).says` tells the person what that model will
actually do. A value a model is documented to refuse is never sent; an unknown model gets no parameters at all.

Sources (read 2026-12-13, the 5.6 models 2026-12-24): Anthropic, "Thinking" (per-model table of thinking values), "Effort" (levels per
model) and "Fix a thinking block bound to a different conversation" (block_binding, beta
thinking-binding-controls-2026-08-01); the other providers' pages are named above their table below.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

MODES = {"default": "Default", "off": "Off", "between": "Between steps", "adaptive": "Adaptive"}
EFFORTS = {"default": "Default", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high",
           "max": "Max"}
MODE_HELP = {"default": "each model's own setting (Claude: its lowest)", "off": "fastest and cheapest",
             "between": "thinks only between tool calls", "adaptive": "the model decides when to think"}
_ALIASES = {"on": "adaptive", "disabled": "off", "none": "off", "between_tools": "between"}

BINDING_BETA = "thinking-binding-controls-2026-08-01"
_LEVELS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]


@dataclass(frozen=True)
class Plan:
    kwargs: dict = field(default_factory=dict)  # passed to the chat model's constructor
    says: str = ""  # what this model does with the choice, in the person's words


def choice(env: Mapping[str, str], cfg) -> tuple[str, str]:
    """(thinking, effort): the environment overrides the saved choice; a value that means nothing is ignored."""
    thinking = mode(env.get("SNIFFDOG_AGENT_THINKING", "")) or mode(getattr(cfg, "thinking", "")) or "default"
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
    """thinking "default" leaves the mode to the model: Claude gets its lowest (as before), the others their own."""
    provider, _, name = spec.partition(":")
    if provider == "anthropic" or (provider == "opencode" and name.startswith("claude-")):
        return _claude(name, "off" if thinking == "default" else thinking, effort)
    if thinking == "default" and effort == "default":
        return Plan(says=f"{name or spec}: its provider's default")
    if provider == "openrouter":
        return _openrouter(name, thinking, effort)
    if provider in ("openai", "google", "groq"):
        return _reasoning_effort(provider, name, thinking, effort)
    if provider == "local" and thinking == "off":
        return Plan({"reasoning_effort": "none"}, f"{name}: thinking off, if its server can do that (Ollama can)")
    return Plan(says=f"{name or spec}: no thinking settings known for this model; it runs with its defaults")


# ── Claude ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _ClaudeModel:
    off: str | None  # the lowest thinking value it accepts: "disabled", "between_tools", or None (always thinks)
    adaptive: bool = True  # accepts {"type": "adaptive"}; False: extended thinking (enabled + budget) instead
    binding: bool = False  # accepts block_binding (drop thinking bound to a rewritten history)
    off_max_effort: str | None = None  # with thinking off, effort above this is refused
    efforts: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")  # () = no effort setting


_CLAUDE: list[tuple[str, _ClaudeModel]] = [
    ("claude-opus-5-6", _ClaudeModel(off=None, binding=True)),
    ("claude-sonnet-5-6", _ClaudeModel(off=None, binding=True)),
    ("claude-opus-5-5", _ClaudeModel(off=None, binding=True)),
    ("claude-sonnet-5-5", _ClaudeModel(off="between_tools", binding=True, off_max_effort="high")),
    ("claude-haiku-5-5", _ClaudeModel(off="disabled", binding=True, off_max_effort="high")),
    ("claude-fable-5-2", _ClaudeModel(off=None, binding=True)),
    ("claude-mythos-5-2", _ClaudeModel(off=None, binding=True)),
    ("claude-fable-5-1", _ClaudeModel(off=None, binding=True)),
    ("claude-mythos-5-1", _ClaudeModel(off=None, binding=True)),
    ("claude-fable-5", _ClaudeModel(off=None)),
    ("claude-mythos-5", _ClaudeModel(off=None)),
    ("claude-mythos-preview", _ClaudeModel(off=None, efforts=("low", "medium", "high", "max"))),
    ("claude-opus-5", _ClaudeModel(off="disabled", off_max_effort="high")),
    ("claude-sonnet-5", _ClaudeModel(off="disabled")),
    ("claude-opus-4-8", _ClaudeModel(off="disabled")),
    ("claude-opus-4-7", _ClaudeModel(off="disabled")),
    ("claude-opus-4-6", _ClaudeModel(off="disabled", efforts=("low", "medium", "high", "max"))),
    ("claude-sonnet-4-6", _ClaudeModel(off="disabled", efforts=("low", "medium", "high", "max"))),
    ("claude-opus-4-5", _ClaudeModel(off="disabled", adaptive=False, efforts=("low", "medium", "high"))),
    ("claude-sonnet-4-5", _ClaudeModel(off="disabled", adaptive=False, efforts=())),
    ("claude-haiku-4-5", _ClaudeModel(off="disabled", adaptive=False, efforts=())),
]
_EXTENDED_BUDGET = 2048  # below the 4096 max_tokens the agent's Claude models are built with
_ROOM = 16384  # max_tokens when the model thinks: thinking counts towards it
_ROOM_HARD = 32768  # ... at extra high or max effort


def _version(name: str) -> tuple[int, int] | None:
    v = re.fullmatch(r"claude-[a-z]+-(\d{1,2})(?:-(\d{1,2}))?", name)
    return (int(v[1]), int(v[2] or 0)) if v else None


_NEWEST = max(v for v in (_version(name) for name, _ in _CLAUDE) if v)


def _claude_model(name: str) -> _ClaudeModel | None:
    """What this version accepts. Never by the beginning of the name: Opus 5.6 refuses what Opus 5 takes. A version that is newer than
    all of these is taken to be like the newest one, because each since 5.5 has refused what older ones allowed."""
    bare = re.sub(r"[-@]\d{8}$", "", name)  # claude-opus-4-5-20251101
    known, new = dict(_CLAUDE), _version(bare)
    return known.get(bare) or (known["claude-opus-5-6"] if new and new > _NEWEST else None)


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
    if (v := _version(name)) and v > _NEWEST:
        says += f" (newer than this Sniffdog: treated like Claude {'.'.join(map(str, _NEWEST))})"
    if effort != "default":
        lowest_thinking = kwargs["thinking"]["type"] in ("disabled", "between_tools")
        if not m.efforts:
            says += ", no effort setting on this model"
        elif lowest_thinking and m.off_max_effort and _rank(effort) > _rank(m.off_max_effort):
            says += f", {EFFORTS[m.off_max_effort].lower()} effort (the most it allows with thinking off)"
            kwargs["effort"] = m.off_max_effort
        else:
            near = _nearest(effort, m.efforts)
            says += f", {EFFORTS[near].lower()} effort" + (" (the most it allows)" if near != effort else "")
            kwargs["effort"] = near
    if kwargs["thinking"]["type"] in ("adaptive", "enabled"):
        kwargs["max_tokens"] = _ROOM_HARD if kwargs.get("effort") in ("xhigh", "max") else _ROOM
    return Plan(kwargs=kwargs, says=f"{name}: {says}")


def _rank(effort: str) -> int:
    return _LEVELS.index(effort)


def _nearest(effort: str, accepted: tuple[str, ...]) -> str:
    """The accepted level closest to the chosen one, preferring the one below (it never costs more than asked)."""
    if effort in accepted:
        return effort
    below = [a for a in accepted if _rank(a) < _rank(effort) and a != "none"]
    return below[-1] if below else min((a for a in accepted if a != "none"), key=_rank)


# ── OpenAI-style providers ────────────────────────────────────────────────────
# Sources (read 2026-12-13): OpenAI reasoning guide and model pages; Google AI Studio "OpenAI compatibility" and
# "Thinking"; Groq "Reasoning" and API reference; OpenRouter "Reasoning tokens". A model not listed gets nothing.

_REASONING: list[tuple[str, str, tuple[str, ...]]] = [  # (provider, model prefix, accepted values, low to high)
    ("openai", "gpt-5.6", ("none", "low", "medium", "high", "xhigh", "max")),
    ("openai", "gpt-5.5", ("none", "low", "medium", "high", "xhigh")),
    ("openai", "gpt-6.3-astra", ("low", "medium", "high", "xhigh", "max")),
    ("openai", "o3", ("low", "medium", "high")),
    ("google", "gemini-4-neon", ("low", "medium", "high", "xhigh")),
    ("google", "gemini-4-hydrogen", ("low", "medium", "high", "xhigh")),
    ("google", "gemini-4", ("low", "medium", "high")),
    ("google", "gemini-3", ("low", "medium", "high")),
    ("google", "gemini-2.5-pro", ("low", "medium", "high")),  # Pro can't turn thinking off
    ("google", "gemini-2.5", ("none", "low", "medium", "high")),
    ("groq", "openai/gpt-oss", ("low", "medium", "high")),
    ("groq", "qwen/qwen3.8", ("none", "low", "medium", "high")),
    ("groq", "qwen/qwen3", ("none",)),
    ("groq", "meta-models/muse-spark", ("low", "medium", "high", "xhigh")),
]


def _reasoning_effort(provider: str, name: str, thinking: str, effort: str) -> Plan:
    bare = name.removeprefix("models/")
    accepted = next((a for p, prefix, a in _REASONING if p == provider and bare.startswith(prefix)), None)
    if accepted is None:
        return Plan(says=f"{name}: no thinking settings known for this model; it runs with its defaults")
    levels = [a for a in accepted if a != "none"]
    if thinking == "default":
        thinking = "adaptive"  # only an effort was chosen: apply it, the mode stays the model's
    if thinking == "off" and "none" in accepted:
        return Plan({"reasoning_effort": "none"}, f"{name}: thinking off")
    if thinking in ("off", "between"):
        if not levels:
            return Plan(says=f"{name}: thinking can't be lowered; its default")
        why = "can't turn thinking off" if thinking == "off" else "no between-steps mode"
        return Plan({"reasoning_effort": levels[0]}, f"{name}: {why}: {levels[0]} effort")
    if effort == "default" or not levels:
        return Plan(says=f"{name}: thinks with its default effort")
    near = _nearest(effort, accepted)
    return Plan({"reasoning_effort": near},
                f"{name}: {EFFORTS[near].lower()} effort" + (" (the most it allows)" if near != effort else ""))


def _openrouter(name: str, thinking: str, effort: str) -> Plan:
    """OpenRouter takes one reasoning object for every model and fits it to the model (nearest level)."""
    if thinking in ("off", "between"):  # "default" with an effort falls through to the effort below  # "none" is refused by models that must reason; "minimal" never is
        return Plan({"extra_body": {"reasoning": {"effort": "minimal"}}},
                    f"{name}: the least thinking the model allows (OpenRouter fits it to the model)")
    if effort == "default":
        return Plan(says=f"{name}: thinks with its default effort")
    return Plan({"extra_body": {"reasoning": {"effort": effort}}},
                f"{name}: {EFFORTS[effort].lower()} effort (OpenRouter fits it to the model)")
