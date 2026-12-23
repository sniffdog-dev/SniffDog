"""Hold an answer that says "I changed it" against the tools that really ran.

A model can write that it changed, tested or proposed something without having called the tool that does it. The
person on call may act on that sentence, so a claim with no successful step behind it gets one line under the answer.
Only first-person claims are read: "the image was updated" is often a true report of someone else's change.
"""

from __future__ import annotations

import re
from typing import Sequence

_I = r"\bI(?:\s+have|\s+had|['’]ve)?(?:\s+(?:also|already|now|then|just|successfully|temporarily|first))*\s+"
_NOT_NOTHING = r"(?!\s+(?:nothing|none|no\b))"
# "I added a comment" and "I added that to memory" are about Sniffdog's own records, not the cluster
_NOT_A_RECORD = r"(?![^.!?\n]{0,30}?\b(?:to\s+(?:my\s+)?memory|notes?|comment|incident|reminder)\b)"
_NOT_AN_IDEA = r"(?![^.!?\n]{0,30}?\b(?:hypothesis|theory|idea|assumption)\b)"  # "I tested that theory"

# verbs that mean a cluster change by themselves, and ordinary ones that need the sentence to name what was changed
_ACTS = r"(?:patched|deployed|restarted|scaled|shipped|reverted|applied|fixed|rolled(?:\s+(?:it|them|the\s+\w+))?\s+back)"
_EDITS = (r"(?:changed|raised|increased|lowered|reduced|bumped|updated|switched|corrected|added|removed|created|deleted|"
          r"set(?!\s+out)|made\s+(?:the|a|this|that)\s+(?:change|fix))")
_OF_THE_CLUSTER = (r"(?=[^.!?\n]*?(?:\b(?:deployment|pod|container|limit|request|replica|env|variable|secret|configmap|"
                   r"service|probe|image|node|selector|toleration|polic|quota|volume|namespace|rollout|revision|change|fix)"
                   r"|\b\d+(?:Mi|Gi|m)\b|\b(?-i:[A-Z]{2,}(?:_[A-Z0-9]+)+)\b))")
SAID = {
    "changed": (_I + _ACTS + r"\b" + _NOT_NOTHING + _NOT_A_RECORD,
                _I + _EDITS + r"\b" + _NOT_NOTHING + _NOT_A_RECORD + _OF_THE_CLUSTER),
    "tested": (_I + r"(?:tested\b" + _NOT_NOTHING + _NOT_AN_IDEA + r"|ran\s+(?:the|a)\s+(?:test|canary)\b)",
               r"\bI\b[^.!?\n]{0,90}?\band\s+(?:then\s+)?tested\b" + _NOT_NOTHING,
               r"\byou approved (?:it\b|the (?:test|change|fix)\b)"),
    "proposed": (_I + r"proposed\b" + _NOT_NOTHING,),
}
# the tools whose success makes each claim true
DOES = {
    "changed": {"ship_change", "run_canary", "test_change", "practice"},  # test_change applies what can't be copied
    "tested": {"test_change", "run_canary", "ship_change", "dry_run_fix"},
    "proposed": {"propose_change", "plan_fixes", "test_change", "ship_change", "run_canary", "list_fixes", "show_fix"},
}
MISSING = {"changed": "no change was applied", "tested": "no test ran", "proposed": "no change was proposed"}
MARK = "Sniffdog check:"

_UNREAL = re.compile(r"\b(?:if|once|unless|until|when|whether|before|have|has|had|did)\s+$", re.I)  # "once I've tested"


def _says(answer: str, patterns: tuple[str, ...]) -> bool:
    for sentence in re.split(r"(?<=[.!?])\s+|\n", answer):
        for pattern in patterns:
            found = re.search(pattern, sentence, re.I)
            if found and not _UNREAL.search(sentence[:found.start()]):
                return True
    return False


def _succeeded(message) -> bool:
    if getattr(message, "type", "") != "tool" or getattr(message, "status", "") == "error":
        return False  # a declined approval comes back with status "error"
    text = str(message.content).lstrip()
    return not re.match(r'ERROR|\{\s*"error"|\{\s*"status": "not_proposed"', text)  # the agent writes its results over several lines


def unsupported(answer: str, messages: Sequence) -> list[str]:
    """The kinds of claim in ``answer`` that no successful tool call in ``messages`` backs."""
    did = {m.name for m in messages if _succeeded(m)}
    return [kind for kind, patterns in SAID.items() if _says(answer, patterns) and not did & DOES[kind]]


def _words(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type", "text") == "text")


def correct(message, messages: Sequence):
    """``message`` with the correction under it, or as it was. A message that calls a tool is not an answer yet."""
    if getattr(message, "type", "") != "ai" or getattr(message, "tool_calls", None):
        return message
    said = _words(message.content)
    missing = [] if MARK in said else unsupported(said, messages)
    if not missing:
        return message
    what = " and ".join(MISSING[kind] for kind in missing)
    note = f"\n\n{MARK} {what} in this conversation, although the answer says so."
    content = message.content + note if isinstance(message.content, str) else [*message.content,
                                                                              {"type": "text", "text": note}]
    return message.model_copy(update={"content": content})


def claim_check():
    """Agent middleware: the finished answer is corrected before anyone reads it or it is saved."""
    from langchain.agents.middleware import AgentMiddleware

    def checked(request, response):
        replies = getattr(response, "result", None) or []
        for i, reply in enumerate(replies):
            replies[i] = correct(reply, request.state.get("messages", []))
        return response

    class ClaimCheck(AgentMiddleware):
        def wrap_model_call(self, request, handler):
            return checked(request, handler(request))

        async def awrap_model_call(self, request, handler):
            return checked(request, await handler(request))

    return ClaimCheck()
