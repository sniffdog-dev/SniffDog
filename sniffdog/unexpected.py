"""What a person reads when something fails that no command expected: a line or two they can act on, never a stack trace.
The trace goes into a file, for a bug report. Loaded only when it is needed."""

from __future__ import annotations

import errno
import os
import platform
import sys
import tempfile
import traceback
from pathlib import Path

ISSUES = "https://github.com/sniffdog-dev/SniffDog/issues"
FULL = (errno.ENOSPC, getattr(errno, "EDQUOT", -1))
FULL_ON_WINDOWS = (39, 112)


def went_away(exc: BaseException) -> bool:
    """The reader of our output has gone (`sniffdog brief | head`): that is no failure."""
    return isinstance(exc, BrokenPipeError) or (isinstance(exc, OSError) and exc.errno in (errno.EPIPE, errno.EINVAL)
                                                and exc.filename is None and os.name == "nt" and not sys.stdout.isatty())


def on_this_machine(exc: BaseException) -> str:
    """What is wrong with this machine's disk or with Sniffdog's own files, and what to do; empty when it is something else."""
    from .backends import HOME

    kind, said = type(exc).__name__, str(exc).lower()
    if (isinstance(exc, OSError) and (exc.errno in FULL or getattr(exc, "winerror", None) in FULL_ON_WINDOWS)) or "disk is full" in said:
        return f"The disk is full, so Sniffdog could not save its records ({HOME}). Free some space, then run this again."
    if kind == "OperationalError" and "locked" in said:
        return "Another Sniffdog is writing its records right now. Run this again in a moment."
    if kind == "DatabaseError" or "not a database" in said or "malformed" in said:
        return (f"One of Sniffdog's own files in {HOME} is damaged ({exc}). Move that folder away and Sniffdog starts with an "
                "empty one; nothing in your cluster depends on it.")
    at = Path(str(exc.filename)) if isinstance(exc, OSError) and isinstance(exc.filename, (str, os.PathLike)) else None
    ours = at is not None and (at == HOME or HOME in at.parents or at in HOME.parents)
    if ours or (isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS)) or (
            kind == "OperationalError" and ("unable to open" in said or "readonly" in said)):
        return _no_place(exc.filename if at else HOME)
    return ""


def _no_place(where) -> str:
    from .backends import HOME

    # a file where a folder belongs: on Windows the error names the file, on Linux and macOS it names the folder below it
    blocker = next((p for p in (HOME, *HOME.parents) if p.is_file()), None)
    what = f"{HOME}, where it keeps its records: {blocker} is a file, not a folder. Move it away" if blocker else f"{where}. Correct the permissions"
    return f"Sniffdog can't write to {what}, or set SNIFFDOG_HOME to a folder of your own, then run this again."


def home_trouble() -> str:
    """What is wrong with the folder in which Sniffdog keeps its records; "" when it can be written."""
    from .backends import HOME, own_folder

    try:
        own_folder()
        with tempfile.TemporaryFile(dir=HOME):
            return ""
    except OSError as exc:
        return on_this_machine(exc) or _no_place(HOME)


def explain(exc: BaseException) -> str:
    """What is wrong and what to do, for what goes wrong on people's machines; empty for anything else."""
    from backend.harness import kube

    from .backends import CLIError

    if isinstance(exc, CLIError):
        return str(exc)
    if text := getattr(exc, "sentence", None) or on_this_machine(exc):
        return text
    if kube.is_connection_problem(exc) or getattr(exc, "status", None):
        return " ".join(kube.explain(exc, context=kube.current_context()))
    return ""


def keep(exc: BaseException) -> Path | None:
    """The stack trace, in a file of its own; without the values of secrets it may quote."""
    from backend.harness.redaction import redact_text

    from . import __version__
    from .backends import HOME

    command = next((a for a in sys.argv[1:] if not a.startswith("-")), "")
    text = (f"sniffdog {__version__} · Python {platform.python_version()} · {platform.platform()} · {command}\n\n"
            + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    for folder in (HOME, Path(tempfile.gettempdir())):
        try:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "last-error.txt"
            path.write_text(redact_text(text)[0], encoding="utf-8")
            return path
        except OSError:
            continue
    return None


def say(exc: BaseException) -> int:
    """Tell the person, and return the exit code."""
    from rich.markup import escape

    from . import kit

    if went_away(exc):
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # nothing more is written to it, also not while closing
        return 0
    con = kit.console()
    if text := explain(exc):
        con.print(f"[red]error:[/] {escape(text)}")
        return 1
    first = (str(exc).splitlines() or [""])[0][:200]
    con.print(f"[red]error:[/] Sniffdog ran into something it did not expect: {escape(type(exc).__name__)}"
              + (f": {escape(first)}" if first else "") + ".")
    if path := keep(exc):
        con.print(f"  [muted]The details are in[/] {escape(str(path))}")
    con.print(f"  [muted]Please tell us, so that it gets fixed:[/] {ISSUES}")
    return 1
