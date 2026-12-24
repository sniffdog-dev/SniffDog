"""One yes is enough.

Starting a test is what puts the approval in front of a person: the exact change, and a question only they can answer. Some
models do not see that. Told "yes, test it", they answer that they need approval first, and ask again in words, over and over.
Here the harness notices that a person agreed to something that is waiting and the model answered without doing it, and has it
answer once more. Nothing is approved by this: the approval that follows is the same as ever, and a no there stays a no.

A yes only ever starts what it names: "yes" or "test it" a test, and nothing but a word about shipping a change to production.
"""

from __future__ import annotations

import json
import re

_GO = re.compile(r"^(yes|yep|yeah|yup|sure|ok|okay|please|go ahead|go for it|do it|do that|fine|agreed)\b")
_TEST = re.compile(r"\b(test|try) (it|that|this|them|one|the|a|on)\b")
_SHIP = re.compile(r"\b(ship|promote|apply|roll out) (it|that|this|them|the)\b|\broll it out\b|^(yes |ok |okay |sure )?ship$")
# a condition, a doubt, a change of mind, another time: the model has to read it, and answer
_NOT_PLAIN = re.compile(r"\?|\b(no|not|don'?t|never|wait|later|tomorrow|tonight|but|instead|why|what|how|which|if|unless|until|after|"
                        r"before|stop|cancel|should|except)\b")
_ANOTHER = re.compile(r"\b(other|another|different|second|next)\b")
MAX_WORDS = 14


def _plain(said: str) -> str:
    return " ".join(re.sub(r"[,.!;:]", " ", said.lower().replace("’", "'")).split())


def _waiting(messages) -> tuple[str, str, int] | None:
    """(the step that can be taken now, the submission, where in the conversation it began to wait)."""
    now = None
    for i, m in enumerate(messages):
        if getattr(m, "type", "") != "tool" or getattr(m, "name", "") not in ("propose_change", "test_change", "ship_change"):
            continue
        text = str(m.content)
        sid = re.search(r'"submission_id":\s*"([^"]+)"', text)
        if m.name == "propose_change":
            if sid and re.search(r'"status":\s*"awaiting_approval"', text):
                now = ("test_change", sid.group(1), i)
        elif m.name == "test_change" and getattr(m, "status", "") != "error" and sid and (
                re.search(r'"words":\s*"(proven|weak proof)"', text)
                or re.search(r'"on_part":\s*true', text) and re.search(r'"words":\s*"improved"', text)):  # the rest of its pods wait
            now = ("ship_change", sid.group(1), i)
        else:  # it ran and did not work, it was declined, or it is shipped: nothing waits any more
            now = None
    return now


def owed(messages) -> tuple[str, str] | None:
    """(tool, submission id) when a person agreed to a step that is waiting and it has not been taken."""
    from . import feed

    at = next((i for i in range(len(messages) - 1, -1, -1) if getattr(messages[i], "type", "") == "human"), None)
    waiting = _waiting(messages)
    if at is None or waiting is None:
        return None
    step, sid, since = waiting
    said = _plain(feed.split(str(messages[at].content))[0])
    if _NOT_PLAIN.search(said) or len(said.split()) > MAX_WORDS or _ANOTHER.search(said) and since < at:
        return None
    agreed = _SHIP.search(said) if step == "ship_change" else _GO.search(said) or _TEST.search(said)
    return (step, sid) if agreed else None


def _reminder(step: str, sid: str) -> str:
    what = "this test" if step == "test_change" else "shipping this"
    return (f"(A note from Sniffdog, not from the person.) The person has said yes to {what}. Call {step} with submission_id "
            f"{json.dumps(sid)} now. It shows them the exact change and asks for their approval itself: do not ask for it in words.")


def follow_through():
    """Agent middleware for every model."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import HumanMessage

    def again(request, response):
        """The request to answer once more, or None when the answer stands."""
        answer = next((m for m in reversed(getattr(response, "result", None) or []) if getattr(m, "type", "") == "ai"), None)
        if answer is None or getattr(answer, "tool_calls", None):
            return None
        step = owed(request.messages)
        if step is None or not any(getattr(t, "name", "") == step[0] for t in request.tools or []):
            return None
        said = [answer] if answer.content else []
        return request.override(messages=[*request.messages, *said, HumanMessage(content=_reminder(*step))])

    class FollowThrough(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            response = handler(request)
            more = again(request, response)
            return handler(more) if more is not None else response

        async def awrap_model_call(self, request, handler):
            response = await handler(request)
            more = again(request, response)
            return await handler(more) if more is not None else response

    return FollowThrough()
