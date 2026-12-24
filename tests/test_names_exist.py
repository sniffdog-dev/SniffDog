"""Every name our code takes from our own modules is there. Many are only imported at the moment they are needed, so one that was
renamed is noticed when a person gets there: after a merge, the look after a closed terminal ended in an ImportError."""

import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted(p for folder in ("sniffdog", "backend") for p in (ROOT / folder).rglob("*.py"))


def module(name: str):
    """A module; None when ours lacks it; False when it needs a package that is not installed here."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        return None if (exc.name or "").split(".")[0] in ("sniffdog", "backend") else False


def missing(path: Path) -> list[str]:
    package = path.relative_to(ROOT).parent.parts
    tree, bad, aliases, stored = ast.parse(path.read_text(encoding="utf-8")), [], {}, set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            base = package[:len(package) - n.level + 1] if n.level else ()
            name = ".".join([*base, *filter(None, [n.module])])
            if name.split(".")[0] not in ("sniffdog", "backend") or (found := module(name)) is False:
                continue
            for a in n.names:
                if found is None or not (hasattr(found, a.name) or module(f"{name}.{a.name}") is not None):
                    bad.append(f"line {n.lineno}: {name} has no {a.name}")
                elif type(it := getattr(found, a.name, None)).__name__ == "module":
                    aliases.setdefault(a.asname or a.name, []).append(it)
        elif isinstance(n, ast.arg) or isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            stored.add(n.arg if isinstance(n, ast.arg) else n.id)
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and isinstance(n.ctx, ast.Load):
            of = aliases.get(n.value.id)
            if of and n.value.id not in stored and not any(hasattr(m, n.attr) for m in of):
                bad.append(f"line {n.lineno}: {of[0].__name__} has no {n.attr}")
    return bad


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_what_a_file_takes_from_the_others_is_there(path):
    assert not missing(path)
