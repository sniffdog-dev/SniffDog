"""Modules loaded when they are first used: every command pays for what the CLI imports at its start."""

from __future__ import annotations

import importlib


class Later:
    """Stands for a module until something in it is asked for."""

    def __init__(self, name: str) -> None:
        self.__dict__["_name"] = name

    def __getattr__(self, what: str):
        return getattr(importlib.import_module(self._name), what)

    def __setattr__(self, what: str, value) -> None:
        setattr(importlib.import_module(self._name), what, value)

    def __delattr__(self, what: str) -> None:
        delattr(importlib.import_module(self._name), what)


httpx = Later("httpx")
