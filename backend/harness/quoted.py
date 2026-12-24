"""Words from elsewhere (a cluster, Git, a log, an agent, the name of a person) in text that goes to GitHub or GitLab: they stay
words. A cron schedule like @daily would call a stranger of that name, "error #500" would link an issue, and a pipe or a backtick in a
value would take a table apart."""

from __future__ import annotations

import re

_CALLS = re.compile(r"(?<![\w/.&-])([@#])(?=\w)")


def quiet(text) -> str:
    """For titles and commit messages: nobody is called by an @, and no issue by its number."""
    return _CALLS.sub("\\1\u200b", str(text or ""))


def words(text) -> str:
    """For a line of Markdown: no link, picture, heading or HTML comes out of it either. What stands in backticks stays as it is."""
    parts = re.split(r"(`+[^`]+`+)", " ".join(str(text or "").split()))
    return "".join(p if i % 2 else re.sub(r"([\[\]*])", r"\\\1", quiet(p).replace("<", "&lt;")) for i, p in enumerate(parts))


def code(value, *, cell: bool = False) -> str:
    """A value as it is, in backticks, whatever is in it. ``cell``: in a table, where a pipe would begin the next column."""
    text = " ".join(str(value).split()) or '""'
    fence = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    pad = " " if "`" in (text[0], text[-1]) else ""
    return fence + pad + (text.replace("|", "\\|") if cell else text) + pad + fence
