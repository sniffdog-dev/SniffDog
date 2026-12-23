"""A small model can find the cause and then make the same call again and again, until the question no longer fits in
its memory. The second time it is told so; after the third it has to answer from what it has."""

from __future__ import annotations

import json
from collections import Counter

LIMIT = 3
TOLD = ("\n\nYou already made this call for this question. Do not make it again: answer now from the results you have.")
STOPPED = "I kept making the same check, so I stopped there. The results are above; ask about one part of it."


def _key(call: dict) -> str:
    return json.dumps([call.get("name"), call.get("args")], sort_keys=True, default=str)


def times_asked(messages) -> Counter:
    """How often each call was made since the person's last message."""
    asked: Counter = Counter()
    for m in messages:
        if getattr(m, "type", "") == "human":
            asked.clear()
        asked.update(_key(c) for c in getattr(m, "tool_calls", None) or [])
    return asked


def repeat_guard():
    """Agent middleware for models on this machine."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    def stuck(request) -> bool:
        return max(times_asked(request.messages).values(), default=0) >= LIMIT

    def answer_only(response):
        for i, m in enumerate(getattr(response, "result", None) or []):
            if getattr(m, "tool_calls", None):
                response.result[i] = m.model_copy(update={"tool_calls": [], "content": m.content or STOPPED})
        return response

    def told(request, reply):
        again = times_asked(request.state.get("messages", []))[_key(request.tool_call)] > 1
        if not again or not isinstance(reply, ToolMessage) or not isinstance(reply.content, str):
            return reply
        return reply.model_copy(update={"content": reply.content + TOLD})

    class RepeatGuard(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return answer_only(handler(request.override(tools=[]))) if stuck(request) else handler(request)

        async def awrap_model_call(self, request, handler):
            return answer_only(await handler(request.override(tools=[]))) if stuck(request) else await handler(request)

        def wrap_tool_call(self, request, handler):
            return told(request, handler(request))

        async def awrap_tool_call(self, request, handler):
            return told(request, await handler(request))

    return RepeatGuard()
