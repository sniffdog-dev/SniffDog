"""An answer as a person reads it on a terminal in the middle of an incident: the finding first, then what settles it, the
doubt and the question, in their words. Every model writes more than that, whatever it is told, so what is over the length is
kept for ``/more`` instead of being shown, and the internal names of tools become plain words.

Nothing is rewritten by a model here, and nothing is lost: the first paragraph, code, what is uncertain and the closing
question always stay.
"""

from __future__ import annotations

import re
import textwrap

ROWS = 12  # what an answer may take
WORTH = 4  # fewer hidden lines than this are shown instead

# tool -> what a person calls it
WORDS = {
    "run_canary": "the test", "test_change": "the test", "propose_change": "the proposal", "ship_change": "shipping it",
    "dry_run_fix": "a dry run", "plan_fixes": "the possible fixes", "list_fixes": "earlier fixes", "show_fix": "the fix",
    "list_incidents": "past incidents", "report_incident": "the incident record", "comment_on_fix": "a comment",
    "referee_scorecard": "the scorecard", "promql_query": "Prometheus", "k8s_get": "the cluster", "k8s_describe": "its description",
    "k8s_logs": "the logs", "k8s_events": "the events", "what_died": "the brief", "can_i_leave": "the look ahead", "check_cluster": "the cluster check",
    "what_changed": "the change history", "was_it_me": "the change check", "sleep_thieves": "the noise report",
    "load_skill": "a guide", "write_todos": "the plan",
}
_NAME = re.compile(r"(?:\b(?P<article>the|a|an|my)\s+)?(?P<tick>`?)\b(?P<name>" + "|".join(WORDS) + r")\b(?:\(\))?(?P=tick)"
                   r"(?:\s+(?:tool|call|function)\b)?", re.IGNORECASE)
_FENCE = re.compile(r"(```.*?(?:```|\Z))", re.DOTALL)
_MORE = re.compile(r"\b(details?|detailed|full|fully|everything|all|list|every|explain|write|yaml|manifest|table|report|steps?|long|"
                   r"summar\w+|postmortem|compare|show me)\b", re.IGNORECASE)
_DOUBT = re.compile(r"\b(uncertain\w*|not sure|not proven|weak proof|unknown|can(?:'|’)?t (?:tell|say)|could(?:n(?:'|’)t| not)|"
                    r"did not hold|made things worse|not (?:been )?changed|nothing (?:was|has been) changed|haven(?:'|’)t changed)\b",
                    re.IGNORECASE)
_ITEM = re.compile(r"\s*(?:[-*+•]|\d+[.)])\s")


def plain(text: str) -> str:
    """The same text without the internal names of tools. Code blocks stay as they are."""
    def words(m: re.Match) -> str:
        said = WORDS[m["name"].lower()]
        return said[0].upper() + said[1:] if (m["article"] or m["name"])[0].isupper() else said

    return "".join(part if part.startswith("```") else _NAME.sub(words, part) for part in _FENCE.split(text))


def _blocks(text: str) -> list[str]:
    """Paragraphs, single list items and whole code blocks, in order."""
    out: list[str] = []
    for part in _FENCE.split(text):
        if part.startswith("```"):
            out.append(part)
            continue
        for paragraph in re.split(r"\n\s*\n", part):
            if not paragraph.strip():
                continue
            block: list[str] = []
            for line in paragraph.strip("\n").splitlines():
                if _ITEM.match(line) and block:
                    out.append("\n".join(block))
                    block = []
                block.append(line)
            out.append("\n".join(block))
    return out


def _rows(block: str, width: int) -> int:
    return sum(max(1, len(textwrap.wrap(line, max(20, width - 3)))) for line in block.splitlines())


def _join(blocks: list[str]) -> str:
    out = ""
    for i, b in enumerate(blocks):
        near = i and _ITEM.match(b) and _ITEM.match(blocks[i - 1])
        out += ("\n" if near else "\n\n" if i else "") + b
    return out


def short(text: str, asked: str = "", width: int = 100) -> tuple[str, int]:
    """(what to show, how many lines wait behind /more). An answer someone asked to be long is left alone."""
    blocks = _blocks(text)
    size = [_rows(b, width) for b in blocks]
    if _MORE.search(asked) or sum(size) < ROWS + WORTH or any(b.lstrip().startswith("|") for b in blocks):
        return text, 0
    keep = {0} | {i for i, b in enumerate(blocks) if b.startswith("```")}
    if blocks[-1].rstrip().rstrip("*_`").endswith("?"):
        keep.add(len(blocks) - 1)
    doubt = next((i for i in range(len(blocks) - 1, 0, -1) if _DOUBT.search(blocks[i])), None)
    if doubt is not None:
        keep.add(doubt)
    room = ROWS - sum(size[i] for i in keep)
    for i in range(1, len(blocks)):
        if i in keep:
            continue
        heading = blocks[i].rstrip().rstrip("*").endswith(":") and not _ITEM.match(blocks[i])
        if heading or size[i] > room:
            break  # in order, without holes: what is left out is the rest, not a piece in the middle
        keep.add(i)
        room -= size[i]
    hidden = sum(size) - sum(size[i] for i in keep)
    return (_join([b for i, b in enumerate(blocks) if i in keep]), hidden) if hidden >= WORTH else (text, 0)
