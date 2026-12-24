"""Hearing of a newer version.

Nothing is asked for it: sniffdog.dev names the newest version in its answer to the usage counts, so where those are off
nobody is told. The home screen says it, in one line and at most three times. A release that should not be put off says why,
and is mentioned at every start until it is installed. Only a person at a terminal is told: an agent would start to install
things. The command to run is written here, whatever the server says.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

TIMES, APART = 3, 20 * 3600.0  # how often a plain new version is mentioned, and the time in between
LONGEST = 200
RELEASES = "https://github.com/sniffdog-dev/SniffDog/releases"
_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})")


def _file() -> Path:
    from .backends import HOME

    return Path(HOME) / "newer.json"


def _parts(version: object) -> tuple[int, ...]:
    found = _VERSION.fullmatch(str(version or ""))
    return tuple(map(int, found.groups())) if found else ()


def _newer(version: object) -> bool:
    from . import __version__

    mine = _parts(__version__)  # none for a build in between: whoever runs one knows
    return bool(mine) and _parts(version) > mine


def _known() -> dict:
    try:
        kept = json.loads(_file().read_text(encoding="utf-8"))
        return kept if isinstance(kept, dict) and _newer(kept.get("version")) else {}
    except (OSError, ValueError):
        return {}


def _keep(what: dict) -> None:
    path = _file()
    try:
        part = path.with_name(f"{path.name}.{os.getpid()}")
        part.write_text(json.dumps(what), encoding="utf-8")
        part.replace(path)
    except OSError:
        pass  # said again next time


def heard(answer: object) -> None:
    """What the server answered to the usage counts: {"latest": {"version", "important"?}}, or nothing newer."""
    latest = answer.get("latest") if isinstance(answer, dict) else None
    if not isinstance(latest, dict) or not _newer(latest.get("version")):
        return
    why = "".join(c for c in str(latest.get("important") or "") if c.isprintable()).strip()[:LONGEST]
    known = _known()
    if (known.get("version"), known.get("important", "")) != (latest["version"], why):
        _keep({"version": latest["version"], "important": why, "said": []})


def command() -> str:
    """How this install is brought up to date: the installer again, or where the releases are for one that came another way."""
    if "tools" not in Path(sys.prefix).parts:  # the installer uses `uv tool`
        return RELEASES
    return "irm https://sniffdog.dev/install.ps1 | iex" if sys.platform == "win32" else "curl -fsSL https://sniffdog.dev/install.sh | sh"


def due(now: float | None = None) -> dict:
    """The newer version to mention now, {"version", "important"}, and it counts as mentioned; {} when there is nothing to say."""
    from . import telemetry

    now, known = time.time() if now is None else now, _known()
    said = [t for t in known.get("said") or [] if isinstance(t, (int, float))]
    if not known or not telemetry.stats_enabled():
        return {}
    if not known.get("important") and (len(said) >= TIMES or (said and now - said[-1] < APART)):
        return {}
    _keep({**known, "said": [*said, now][-TIMES:]})
    return {"version": known["version"], "important": known.get("important") or ""}


def tell(con) -> None:
    from rich.markup import escape

    from . import __version__

    if not (new := due()):
        return
    if new["important"]:
        con.print(f"  [change]{new['version']} is out, and it should not wait:[/] {escape(new['important'])}")
        con.print(f"  [muted]to update:[/] [accent]{command()}[/]\n")
    else:
        con.print(f"  [muted]{new['version']} is out (this is {__version__}). To update: {command()}[/]\n")
