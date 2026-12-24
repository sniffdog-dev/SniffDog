"""What a test has written into a workload's pod template, field by field, and how it comes out again.

Others work on the same template. ``kubectl rollout restart`` or ``kubectl set image`` only touch one field of what is there, and a
deploy leaves settings alone that its files don't mention: then their version is the tested change plus their own. So it is not
enough to see whose version is there. The change is a list of edits, and each of them is taken out where it still has the test's
value; whatever else has been changed stays. An edit that is also in the file somebody has applied since is theirs now.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .checks.nodes import quantity


class _Nothing:
    def __repr__(self) -> str:
        return "nothing"


NOTHING = _Nothing()  # there is no such field


@dataclass(frozen=True)
class Entry:
    """A step into a list whose entries have names, as containers and variables do."""

    index: int
    name: str


def _named(*lists) -> bool:
    return all(isinstance(one, list) and all(isinstance(e, dict) and e.get("name") for e in one)
               and len({e["name"] for e in one}) == len(one) for one in lists)


def edits(was, now, path: tuple = ()) -> list[tuple[tuple, object, object]]:
    """[(where, what was there, what the test put there)], each as small as it can be. ``where`` is made of names of fields, of
    ``Entry`` for an entry that was there before, and of a number for one that was added at the end of its list."""
    if was == now:
        return []
    if isinstance(was, dict) and isinstance(now, dict):
        return [e for k in sorted({**was, **now}) for e in edits(was.get(k, NOTHING), now.get(k, NOTHING), (*path, k))]
    if _named(was, now) and [e["name"] for e in was] == [e["name"] for e in now[:len(was)]]:
        return [*(e for i, old in enumerate(was) for e in edits(old, now[i], (*path, Entry(i, old["name"])))),
                *(((*path, i), NOTHING, now[i]) for i in reversed(range(len(was), len(now))))]
    return [(path, was, now)]


def _says(file, value) -> bool:
    """Whether somebody's file has this value: what it doesn't mention doesn't count, and 1024Mi is 1Gi."""
    if isinstance(file, dict) and isinstance(value, dict):
        return all(k in value and _says(v, value[k]) for k, v in file.items())
    if isinstance(file, list) and isinstance(value, list):
        return len(file) == len(value) and all(map(_says, file, value))
    return file == value or None not in (quantity(file), quantity(value)) and quantity(file) == quantity(value)


def taken_out(theirs, was, now, file=NOTHING):
    """The template that is there now, without the test's edits. ``file``: the template in the file somebody has applied since the
    test began, if there is one. What it says stays."""
    if was == now or theirs == was:
        return theirs
    if all(isinstance(x, dict) for x in (theirs, was, now)):
        out = {}
        for k in [*theirs, *(k for k in was if k not in theirs)]:
            of = [x.get(k, NOTHING) for x in (theirs, was, now)]
            left = taken_out(*of, file.get(k, NOTHING) if isinstance(file, dict) else NOTHING)
            if left is not NOTHING:
                out[k] = left
        return out
    if _named(*(x for x in (theirs, was, now) if x is not NOTHING)) and theirs is not NOTHING and NOTHING not in (was, now):
        by, filed = [{e["name"]: e for e in x} for x in (theirs, was, now)], {e["name"]: e for e in file} if _named(file) else {}
        names = [*by[0]]
        for i, name in enumerate(by[1]):  # one that the test had removed goes back to its place
            if name not in by[0]:
                names.insert(min(i, len(names)), name)
        left = [taken_out(*(x.get(name, NOTHING) for x in by), filed.get(name, NOTHING)) for name in names]
        return [e for e in left if e is not NOTHING]
    if theirs != now:
        return theirs  # it is what they have made of it
    return theirs if file is not NOTHING and now is not NOTHING and _says(file, now) else was


def named_in(file, was, now) -> bool:
    """Whether somebody's file says something about every field that the test changes. Then what stands there after their next
    deploy is what the file says, whether that is the tested value or another one."""
    def mentions(path: tuple) -> bool:
        there = file
        for step in path:
            if isinstance(step, Entry) and isinstance(there, list):
                there = next((e for e in there if isinstance(e, dict) and e.get("name") == step.name), NOTHING)
            else:  # an entry that the test has added is a number here, and in no file yet
                there = there.get(step, NOTHING) if isinstance(there, dict) else NOTHING
        return there is not NOTHING

    return all(mentions(path) for path, _, _ in edits(was, now))


# ── for the jobs in the cluster ──────────────────────────────────────────────

def _pointer(at: str, path: tuple) -> str:
    return "/".join([at, *(str(s.index) if isinstance(s, Entry) else str(s).replace("~", "~0").replace("/", "~1") for s in path)])


def out_ops(was, now, at: str) -> list[dict]:
    """``taken_out`` as a JSON patch: only where every edit is still there, at its place."""
    tests, changes, seen = [], [], set()
    for path, before, after in edits(was, now):
        for i, step in enumerate(path):
            if isinstance(step, Entry) and path[:i + 1] not in seen:
                seen.add(path[:i + 1])
                tests.append({"op": "test", "path": f"{_pointer(at, path[:i + 1])}/name", "value": step.name})
        where = _pointer(at, path)
        tests.append({"op": "test", "path": where, "value": None if after is NOTHING else after})
        changes.append({"op": "remove", "path": where} if before is NOTHING else
                       {"op": "add" if after is NOTHING else "replace", "path": where, "value": before})
    return [*tests, *changes]


_STOP = '{{index $.metadata.generation "%s"}}'  # kubectl has no way to say "not", but it fails on this: a number can't be looked into


def stop(why: str) -> str:
    return _STOP % why


def go_text(text: str) -> str:
    """A text as Go's templates have it between quotes, in nothing but ASCII."""
    return '"' + "".join(c if " " <= c <= "~" and c not in '"\\' else f"\\u{ord(c):04x}" if ord(c) <= 0xFFFF else f"\\U{ord(c):08x}"
                         for c in text) + '"'


def go_prints(value, fractions: bool) -> str:
    """What Go's "%v" makes of a value it read from JSON. One kubectl reads whole numbers as such, another reads every number as a
    fraction: a million is 1000000 to the first, and 1e+06 to the second."""
    if isinstance(value, dict):
        return "map[" + " ".join(f"{k}:{go_prints(value[k], fractions)}" for k in sorted(value)) + "]"
    if isinstance(value, list):
        return "[" + " ".join(go_prints(v, fractions) for v in value) + "]"
    if value is None or isinstance(value, bool):
        return {None: "<nil>", True: "true", False: "false"}[value]
    if isinstance(value, str) or not fractions:
        return str(value)
    digits, _, power = f"{Decimal(str(value)).normalize():e}".partition("e")
    return f"{digits}e{int(power):+03d}" if int(power) >= 6 else str(value)


def go_is(what: str, value) -> str:
    """The question whether ``what`` has this value."""
    ways = dict.fromkeys(go_prints(None if value is NOTHING else value, fractions) for fractions in (False, True))
    return "or " + " ".join(f'(eq (printf "%v" {what}) {go_text(way)})' for way in ways)


def unless_all_there(was, now, why: str, first: str = "{{$e := true}}") -> str:
    """A template that kubectl fails on for as long as every edit is still there, at its place (where ``out_ops`` works).
    ``first`` may set $e to false: then it does not matter what is there."""
    seen, looks = [], []
    for n, (path, _, after) in enumerate(edits(was, now)):
        *way, last = path
        found = f"{{{{$e{n} = true}}}}"
        out = (f"{{{{range $i, $x := .}}}}{{{{if eq $i {last}}}}}{{{{if {go_is('$x', after)}}}}}{found}{{{{end}}}}{{{{end}}}}{{{{end}}}}"
               if isinstance(last, int) else f"{{{{if {go_is(f'(index . {go_text(last)})', after)}}}}}{found}{{{{end}}}}")
        for step in reversed(way):
            out = (f"{{{{range $i, $x := .}}}}{{{{if eq $i {step.index}}}}}{{{{with $x}}}}{{{{if {go_is('.name', step.name)}}}}}{out}"
                   "{{end}}{{end}}{{end}}{{end}}" if isinstance(step, Entry) else f"{{{{with index . {go_text(step)}}}}}{out}{{{{end}}}}")
        seen.append(f"$e{n}")
        looks.append(f"{{{{with .spec.template}}}}{out}{{{{end}}}}")
    return (first + "".join(f"{{{{{e} := false}}}}" for e in seen) + "".join(looks)
            + f"{{{{if and $e {' '.join(seen)}}}}}{stop(why)}{{{{end}}}}")
