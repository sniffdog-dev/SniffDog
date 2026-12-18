"""Keys pressed while the program is busy: not drawn over its output, and never an answer to a question not yet seen."""

from __future__ import annotations

import sys
from contextlib import contextmanager


def _terminal() -> int | None:
    try:
        return sys.stdin.fileno() if sys.stdin.isatty() else None
    except (AttributeError, OSError, ValueError):
        return None


def forget() -> None:
    """Drop what was typed so far. Before an approval: a "y" meant for something else must not approve it."""
    fd = _terminal()
    if fd is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios

            termios.tcflush(fd, termios.TCIFLUSH)
        from prompt_toolkit.input import create_input
        from prompt_toolkit.input.typeahead import clear_typeahead

        clear_typeahead(create_input())  # what an earlier prompt had read but not used
    except Exception:  # noqa: BLE001 - an unusual terminal: the question is still asked
        pass


@contextmanager
def unseen():
    """Typing ahead works, but is not echoed into the middle of the output. Windows does not echo it anyway."""
    fd = _terminal()
    if fd is None or sys.platform == "win32":
        yield
        return
    import termios

    try:
        before = termios.tcgetattr(fd)
        now = [*before]
        now[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, now)
    except termios.error:
        yield
        return
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)
