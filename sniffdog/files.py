"""Sniffdog's own small files: written whole or not at all, and changed by one Sniffdog at a time. Several run side by side: a
terminal, the servers of two agents, a hook before every command. Without this, one that dies halfway through leaves half a file,
and of two that change the same file one loses what the other wrote."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

PATIENCE = 2.0  # seconds to wait for another one that writes the same file; then it is written all the same


def read(path: Path | str) -> dict:
    """What a file holds; {} when it is not there or can't be read."""
    try:
        return _held(path)
    except OSError:
        return {}


def _held(path: Path | str) -> dict:
    """{} when there is no such file, or nothing in it that makes sense. One that is there and can't be read raises: what is in it
    must not be written over."""
    until = time.monotonic() + PATIENCE
    while True:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return {}
        except PermissionError:  # Windows, in the moment another one is put in its place
            if os.name != "nt" or time.monotonic() > until:
                raise
            time.sleep(0.005)


def write(path: Path | str, text: str, *, private: bool = False) -> None:
    """The whole file, or the one that was there before. ``private``: from its first moment on only its owner can read it."""
    path = Path(os.path.realpath(path))  # a link into somebody's dotfiles stays a link
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}")
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o666), "w", encoding="utf-8") as fh:
        fh.write(text)
    until = time.monotonic() + PATIENCE
    while True:
        try:
            os.replace(part, path)
            return
        except PermissionError:  # Windows, while somebody reads it
            if time.monotonic() > until:
                part.unlink(missing_ok=True)
                raise
            time.sleep(0.01)


def change(path: Path | str, how: Callable[[dict], dict], *, private: bool = False) -> dict:
    """Read a file, change what it holds and write it, while no other Sniffdog does. Returns what it holds now."""
    with _alone(path):
        data = how(_held(path))
        write(path, json.dumps(data, indent=1), private=private)
        return data


@contextlib.contextmanager
def _alone(path: Path | str) -> Iterator[None]:
    """The system lets go of the lock when its holder dies, so nobody ever waits for one that is gone."""
    lock = Path(f"{path}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+b") as fh:
        until = time.monotonic() + PATIENCE
        while not (mine := _take(fh)) and time.monotonic() < until:
            time.sleep(0.01)
        try:
            yield
        finally:
            if mine:
                _give_back(fh)


def _take(fh) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:  # taken; or a file system without locks, where the time runs out
        return False


def _give_back(fh) -> None:
    with contextlib.suppress(OSError):
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_UN)
