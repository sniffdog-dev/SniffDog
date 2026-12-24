"""The features a person can switch on and off, in one list: the Settings tab, `/settings` in the chat and `sniffdog settings`.

A choice is kept in ``~/.sniffdog/settings.json`` and used from then on, also by what is already running: every feature asks
``on()`` at the moment it would act. A variable set in the environment still wins, and the list says which one it is.

What protects a cluster is not here on purpose. Approvals and the guard are no matter of taste, and a list like this one can be
changed by whoever can run a command, an AI agent included. Standard library only: the guard's fast path reads it too.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import files
from . import guard_context as C

OFF, ON = ("off", "0", "false", "no"), ("on", "1", "true", "yes")
NOT_HERE = "Approvals and the safety guard always stay on: they are not settings."


@dataclass(frozen=True)
class Setting:
    key: str
    group: str
    name: str
    yes: str  # what it does while it is on
    no: str = ""  # what happens instead when it is off
    env: tuple[str, ...] = ()  # variables that decide it when they are set
    choices: tuple[str, ...] = ("on", "off")
    default: str = "on"


ALL: tuple[Setting, ...] = (
    Setting("list", "While you type", "List of services, fixes and commands",
            "A list of what fits opens while you type, typos included.", "The list opens only when you press Tab."),
    Setting("grey", "While you type", "The rest of the line in grey",
            "The likely rest of your line is shown in grey. Tab or the right arrow takes it.", "Nothing is shown ahead of you."),
    Setting("next", "While you type", "The next step on an empty line",
            "An empty line shows what you could do next, such as testing a proposed fix.", "An empty line stays empty."),
    Setting("memory", "Memory", "Memory that comes up by itself",
            "Your notes and what earlier tests taught are shown to the model when the same service or trouble comes up.",
            "The model sees your notes at the start of a session, and looks up more only when it decides to."),
    Setting("meaning", "Memory", "Find notes by meaning",
            "Notes are found even when you ask in other words, with a small model that runs on this machine.",
            "Notes are found by their words only.", ("SNIFFDOG_MEMORY_VECTORS",)),
    Setting("learn", "Memory", "Learn from investigations that went wrong",
            "Sniffdog works on its own mistakes in the background. This uses your AI model, within a small daily limit. With a model on "
            "this computer it waits until you switch it on yourself: `sniffdog settings learn on`.",
            "Nothing runs in the background and nothing is spent on learning.", ("SNIFFDOG_LEARN",)),
    Setting("thinking", "The model", "How it thinks", "How much the model thinks before it answers. More thinking costs more.",
            env=("SNIFFDOG_AGENT_THINKING",), choices=("default", "off", "between", "adaptive"), default="default"),
    Setting("effort", "The model", "How much effort it makes", "Higher effort is slower and costs more.",
            env=("SNIFFDOG_AGENT_EFFORT",), choices=("default", "low", "medium", "high", "xhigh", "max"), default="default"),
    Setting("short", "The model", "Short answers",
            "A long answer shows what matters: the finding, the doubt and the next step. /more shows the rest.",
            "Every answer is shown in full."),
    Setting("home", "Sniffdog itself", "Look at the cluster when it starts",
            "`sniffdog` without a command looks at your cluster and says what matters first.",
            "`sniffdog` without a command opens the chat.", ("SNIFFDOG_HOME_SCREEN",)),
    Setting("held", "Sniffdog itself", "Watch the fixes that shipped",
            "After a fix for a crash ships, Sniffdog checks in Prometheus whether it holds when the same traffic comes back.",
            "A shipped fix is not looked at again unless the trouble returns."),
    Setting("night", "Sniffdog itself", "Gentler at night, in Claude Code",
            "Between midnight and early morning, answers are shorter and prefer what lets you go back to bed.",
            "Answers are the same at any hour.", ("CLAUDE_PLUGIN_OPTION_NIGHT_MODE", "SNIFFDOG_NIGHT_MODE")),
    Setting("counts", "Sniffdog itself", "Count usage anonymously",
            "Sessions, fixes and verdicts are counted, and what a tested fix showed is reported in fixed words, such as "
            "\"out of memory\". Never names, logs, code or the values you set.", "Nothing is counted or reported.",
            ("DO_NOT_TRACK", "SNIFFDOG_TELEMETRY")),
)
_BY_KEY = {s.key: s for s in ALL}


def _file() -> Path:
    return Path(C.home()) / "settings.json"


def _kept() -> dict:
    try:
        kept = json.loads(_file().read_text(encoding="utf-8"))
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def find(key: str) -> Setting:
    if key in _BY_KEY:
        return _BY_KEY[key]
    import difflib

    close = difflib.get_close_matches(key, _BY_KEY, n=1, cutoff=0.5)
    raise ValueError(f"no setting '{key}'" + (f": did you mean {close[0]}?" if close else f". There are {', '.join(_BY_KEY)}."))


def locked(key: str) -> str:
    """The variable that decides this setting, or ""."""
    for name in find(key).env:
        said = os.getenv(name, "").strip().lower()
        if said and not (name == "DO_NOT_TRACK" and said == "0"):
            return name
    return ""


def chosen(key: str) -> bool:
    """Did a person decide this, or is it only how Sniffdog comes?"""
    return bool(locked(key)) or key in _kept()


def value(key: str) -> str:
    s, name = find(key), locked(key)
    if key in ("thinking", "effort"):
        from . import llm, thinking

        return thinking.choice(os.environ, llm.LLMConfig.load())[key == "effort"]
    if name:
        said = os.environ[name].strip().lower()
        return ("off" if name == "DO_NOT_TRACK" or said in OFF else "on")
    kept = _kept().get(key)
    return kept if kept in s.choices else s.default


def on(key: str) -> bool:
    return value(key) != "off"


def put(key: str, to: str) -> str:
    """Keep a choice; returns what it is now. ValueError says, for a person, why it cannot be."""
    s, to = find(key), to.strip().lower()
    to = "on" if to in ON and "on" in s.choices else "off" if to in OFF and "off" in s.choices else to
    if to not in s.choices:
        raise ValueError(f"{key} can be {' or '.join(s.choices) if len(s.choices) == 2 else ', '.join(s.choices)}")
    if name := locked(key):
        raise ValueError(f"{key} is decided by the variable {name}; unset it to choose here")
    if key in ("thinking", "effort"):
        from . import llm

        cfg = llm.LLMConfig.load()
        setattr(cfg, key, to)
        cfg.save()
        return to
    files.change(_file(), lambda kept: dict(sorted({**kept, key: to}.items())))
    return to


def switch(key: str) -> str:
    """The next choice: on to off, or one step along the list."""
    choices = find(key).choices
    now = value(key)
    return put(key, choices[(choices.index(now) + 1) % len(choices)] if now in choices else choices[0])
