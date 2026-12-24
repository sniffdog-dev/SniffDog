"""As much of Go's text/template as the undo jobs of a test use, so that a simulated kubectl can say what the real one would.
tests/control_plane asks the real ones."""

from __future__ import annotations

import json
import re

from backend.harness.own_edits import go_prints

_ACTION = re.compile(r'\{\{((?:"(?:[^"\\]|\\.)*"|[^"{}])*)\}\}')
_TOKEN = re.compile(r'\s*("(?:[^"\\]|\\.)*"|\d+|\$\w*(?:\.\w+)*|(?:\.\w+)+|\.|[()]|\w+)')


class Failed(Exception):
    """What makes kubectl end with an error."""


def run(text: str, data: dict, fractions: bool = False) -> None:
    """Go through the template with this object. ``fractions``: as a kubectl that reads every number as one."""
    actions = _ACTION.findall(text)
    assert "".join("{{" + a + "}}" for a in actions) == text, f"not a template these tests know: {text[:300]}"
    body, rest = _block(actions, 0)
    assert rest == len(actions), "an {{end}} too many"
    _go(body, data, [{"$": data}], fractions)


def _block(actions, i):
    """[(word, header, body, else body)] up to the end of a block, and where it ended."""
    out = []
    while i < len(actions) and actions[i] not in ("end", "else"):
        word = actions[i].split(" ", 1)[0]
        if word not in ("if", "with", "range"):
            out.append(("do", actions[i], [], []))
            i += 1
            continue
        header = actions[i].split(" ", 1)[1]
        body, i = _block(actions, i + 1)
        other = []
        if actions[i] == "else":
            other, i = _block(actions, i + 1)
        assert actions[i] == "end"
        out.append((word, header, body, other))
        i += 1
    return out, i


def _go(nodes, dot, scopes, fractions):
    for word, header, body, other in nodes:
        if word == "do" and (put := re.fullmatch(r"(\$\w+) (:?=) (.+)", header)):
            value = _value(put[3], dot, scopes, fractions)
            if put[2] == ":=":
                scopes[-1][put[1]] = value
            else:
                next(s for s in reversed(scopes) if put[1] in s)[put[1]] = value
        elif word == "do":
            _value(header, dot, scopes, fractions)
        elif word == "range":
            i, x, over = re.fullmatch(r"(\$\w+), (\$\w+) := (.+)", header).groups()
            over = _value(over, dot, scopes, fractions)
            if not isinstance(over, list):
                raise Failed("range can't iterate over it")
            for n, one in enumerate(over):
                _go(body, one, [*scopes, {i: n, x: one}], fractions)
        else:
            value = _value(header, dot, scopes, fractions)
            _go(body if value else other, value if word == "with" and value else dot, [*scopes, {}], fractions)


def _value(text, dot, scopes, fractions):
    tokens = _TOKEN.findall(text)
    assert "".join(tokens) == re.sub(r'("(?:[^"\\]|\\.)*")|\s+', lambda m: m[1] or "", text), text[:300]

    def field(value, names):
        for name in names:
            if name:
                if value is None:
                    raise Failed(f"nil pointer evaluating interface {{}}.{name}")
                value = value.get(name) if isinstance(value, dict) else None
        return value

    def operand(token):
        if token[0] == '"':
            return json.loads(re.sub(r"\\U([0-9a-f]{8})", lambda u: json.dumps(chr(int(u[1], 16)))[1:-1], token))
        if token.isdigit():
            return int(token)
        if token in ("true", "false"):
            return token == "true"
        if token[0] == "$":
            name, *names = token.split(".")
            return field(next(s for s in reversed(scopes) if name in s)[name], names)
        assert token[0] == ".", token
        return field(dot, token.split("."))

    def one():
        token = tokens.pop(0)
        if token != "(":
            return operand(token)
        value = call()
        assert tokens.pop(0) == ")"
        return value

    def call():
        if tokens[0] not in ("eq", "and", "or", "printf", "index"):
            return one()
        name, args = tokens.pop(0), []
        while tokens and tokens[0] != ")":
            args.append(one())
        if name == "eq":
            return args[0] in args[1:]
        if name in ("and", "or"):
            return next((a for a in args if bool(a) != (name == "and")), args[-1])
        if name == "printf":
            assert args[0] == "%v"
            return go_prints(args[1], fractions)
        value = args[0]
        for key in args[1:]:
            if not isinstance(value, dict):
                raise Failed(f"can't index item of type {type(value).__name__}: {key}")
            value = value.get(key)
        return value

    out = call()
    assert not tokens, text[:300]
    return out
