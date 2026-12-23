"""Memory that comes up by itself: what matters now is put in front of the model, whichever model that is.

A model does not know what it does not remember, so it is not asked to look. Sniffdog looks for it, at the moments that count:

* when a person asks something: the notes that answer it;
* when a tool shows a workload or a kind of trouble: the notes that name the workload, and what earlier fixes taught there or
  for the same trouble elsewhere;
* before a change that failed here is proposed again (``agent.propose_change``).

It is little and it is said once: at most ``LINES`` lines at a time, never the same one twice in a conversation. It is placed
beside the evidence instead of in the instructions, so it costs tokens only when it is of use. Finding it takes milliseconds
and no model call, and a memory that cannot be read never holds up an answer.
"""

from __future__ import annotations

import json
import logging
import re
import time

from . import lessons, settings, terms

LINES, CHARS = 3, 700
SURE, NEAR = 0.45, 0.25  # how near a note must be to a question: sharing no telling word with it, and sharing one
EVERYWHERE = frozenset("pod pods node nodes cluster service services namespace namespaces deployment deployments container "
                       "containers log logs kubernetes list show all create delete describe explain".split())  # tell nothing
HEAD = "From memory (notes and earlier tests on this machine; they can be out of date, so check them against what you see):"
QUIET = {"remember", "recall", "write_todos", "test_change", "ship_change", "load_skill", "practice"}
TELL_AGAIN = 3600.0  # seconds: a long session of another agent may have dropped what it was told
_POD = re.compile(r"-(?=[a-z0-9]*\d)[a-z0-9]{6,10}-[a-z0-9]{5}$|-\d+$")
_REF = re.compile(r"(?<![\w./-])([a-z0-9][a-z0-9-]{1,62})/([a-z0-9][a-z0-9-]{1,62})(?![\w./:-])")


def workloads(args: dict, text: str, limit: int = 3) -> list[tuple[str, str]]:
    """The workloads a tool call is about: the one it names, or else those its result lists as `namespace/name`."""
    ns = str(args.get("namespace") or "")
    named = [args.get("deployment"), args.get("name"), _POD.sub("", str(args.get("pod") or ""))]
    kind = str(args.get("kind") or "").lower()
    if kind.startswith("po"):
        named[1] = _POD.sub("", str(named[1] or ""))
    found = [(ns, str(n)) for n in named if n]
    return list(dict.fromkeys(found or _REF.findall(text)))[:limit]


def _fit(lines: list[str]) -> list[str]:
    out, used = [], 0
    for line in dict.fromkeys(lines):
        line = " ".join(line.split())
        if len(out) < LINES and used + len(line) <= CHARS:
            out.append(line)
            used += len(line)
    return out


def _safely(find) -> list[str]:
    try:
        return _fit(find())
    except Exception:  # noqa: BLE001 - an answer without its memory is better than no answer
        logging.getLogger(__name__).debug("memory could not be read", exc_info=True)
        return []


def for_result(tool: str, args: dict, text: str, notes=None, scope: str = "") -> list[str]:
    """What to remember beside a tool's result."""
    if tool in QUIET or text.startswith("ERROR") or not settings.on("memory"):
        return []

    def find() -> list[str]:
        about, trouble = workloads(args, text), terms.symptoms(text)
        if not about and not trouble:
            return []
        past = [f"{it.text} ({lessons.when(it)})" for it in lessons.about(about, trouble, 2, cluster=scope)]
        kept = [n["text"] for n in notes.naming([dep for _, dep in about], scope, 2)] if notes is not None else []
        return kept[:1] + past + kept[1:]

    return _safely(find)


def for_question(question: str, notes=None, scope: str = "") -> list[str]:
    """The notes that answer what a person just asked; none when nothing saved does."""
    if notes is None or len(terms.words(question)) < 2 or not settings.on("memory"):
        return []

    def find() -> list[str]:
        asked = (set(terms.words(question)) | set(terms.same(question))) - EVERYWHERE
        out = []
        for n in notes.search(question, scope, LINES):
            shared = asked & set(terms.words(n["text"]))
            if n["near"] >= SURE or n["near"] >= NEAR and shared or not n["near"] and len(shared) >= 2:
                out.append(n["text"])
        return out

    return _safely(find)


# ── beside the evidence ──────────────────────────────────────────────────────

def beside(text: str, lines: list[str]) -> str:
    return text + f"\n\n{HEAD}\n" + "\n".join(f"- {line}" for line in lines)


def join(text: str, lines: list[str]) -> str:
    """A tool result with its memory: a JSON object stays one, with a `memory` list."""
    if not lines:
        return text
    if text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return json.dumps({**data, "memory": [*(data.get("memory") or []), *lines]}, indent=1, default=str)
    return beside(text, lines)


def split(text: str) -> tuple[str, list[str]]:
    """(the result itself, what memory added): for showing the two apart."""
    if HEAD in text:
        own, _, mine = text.partition(f"\n\n{HEAD}\n")
        return own, [line[2:] for line in mine.splitlines() if line.startswith("- ")]
    if text.lstrip().startswith("{") and '"memory"' in text:
        try:
            data = json.loads(text)
        except ValueError:
            return text, []
        lines = data.get("memory") if isinstance(data, dict) else None
        if isinstance(lines, list):
            return text, [str(line) for line in lines]
    return text, []


def _said(messages) -> str:
    said = "\n".join(str(getattr(m, "content", "")) for m in messages)
    return said + "\n" + said.replace('\\"', '"')  # a line inside a JSON result has its quotes escaped


def _core(line: str) -> str:
    return re.sub(r" \([^()]* ago\)$", "", line)  # "3 days ago" changes, the lesson does not


def memory_feed(notes=None, scope: str = ""):
    """Agent middleware for every model: memory joins the person's question and the tools' results."""
    import asyncio

    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    def asked(state) -> dict | None:
        last = next((m for m in reversed(state.get("messages") or []) if getattr(m, "type", "") == "human"), None)
        if last is None or last is not state["messages"][-1] or not isinstance(last.content, str) or HEAD in last.content:
            return None
        said = _said(state["messages"])
        lines = [x for x in for_question(last.content, notes, scope) if x not in said]
        return {"messages": [last.model_copy(update={"content": beside(last.content, lines)})]} if lines else None

    def add(request, reply):
        if not isinstance(reply, ToolMessage) or not isinstance(reply.content, str) or reply.status == "error":
            return reply
        call = request.tool_call
        lines = for_result(call["name"], call.get("args") or {}, reply.content, notes, scope)
        said = _said(request.state.get("messages") or []) if lines else ""
        return reply.model_copy(update={"content": join(reply.content, [x for x in lines if _core(x) not in said])})

    class MemoryFeed(AgentMiddleware):
        def before_agent(self, state, runtime):
            return asked(state)

        async def abefore_agent(self, state, runtime):
            return await asyncio.to_thread(asked, state)

        def wrap_tool_call(self, request, handler):
            return add(request, handler(request))

        async def awrap_tool_call(self, request, handler):
            return await asyncio.to_thread(add, request, await handler(request))

    return MemoryFeed()


class Told:
    """The same for an AI agent that uses Sniffdog's tools over MCP: one of these per server, which is one per session."""

    def __init__(self) -> None:
        self._at: dict[str, float] = {}

    def add(self, result, tool: str, args: dict, notes=None, scope: str = ""):
        if not isinstance(result, dict):
            return result
        now = time.time()
        lines = [x for x in for_result(tool, args, json.dumps(result, default=str), notes, scope)
                 if now - self._at.get(_core(x), 0.0) > TELL_AGAIN]
        for x in lines:
            self._at[_core(x)] = now
        return {**result, "memory": lines} if lines else result
