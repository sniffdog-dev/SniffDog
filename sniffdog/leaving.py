"""`sniffdog bye`: can I log off?

At the end of a day an engineer asks one question that no dashboard answers: will this leave me alone until I am back?
Here everything Sniffdog can already read is put to that question: what is broken now, what a forecast says will run out
before then, what changed too recently to trust, and what will undo itself or finish while nobody looks. One answer comes
out, with its reasons.

It is a judgement about the future, so it says how far it could see, and it is checked: the next time that person looks,
Sniffdog says whether it was right, and keeps count of both kinds. Read-only, and it needs no model.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import time
from typing import Any

from rich.markup import escape
from rich.text import Text

from . import files

SETTLE = 1800.0  # a change this recent has not been through much yet
AWAY = 3 * 3600.0  # someone who looks again sooner has not been away
LONGEST = 7 * 86400.0
MORNING = 9  # when people are back, unless they say otherwise
EVENING = 16  # from this hour the first screen offers to answer it
GO, WAIT, STAY, UNSURE = "go", "wait", "stay", "unsure"


# ── until when ───────────────────────────────────────────────────────────────

def back_at(now: float, text: str = "") -> float:
    """When the person is back: the next working morning, or what they said (`14h`, `3d`, `07:30`)."""
    text, local = text.strip().lower(), _dt.datetime.fromtimestamp(now)
    if text and ":" not in text:
        from backend.harness.undo import parse_duration

        try:
            return now + parse_duration(text, low=3600, high=int(LONGEST))
        except ValueError:
            raise ValueError(f"could not read {text!r}: say a time (07:30), or how long from 1h to 7d") from None
    hour, minute = MORNING, 0
    if text:
        try:
            at = _dt.datetime.strptime(text, "%H:%M")
        except ValueError:
            raise ValueError(f"could not read {text!r}: say a time (07:30), or how long from 1h to 7d") from None
        hour, minute = at.hour, at.minute
    day = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if text:
        return (day if day > local else day + _dt.timedelta(days=1)).timestamp()
    if day.timestamp() - now < AWAY:
        day += _dt.timedelta(days=1)
    while day.weekday() >= 5:
        day += _dt.timedelta(days=1)
    return day.timestamp()


def _when(t: float, now: float) -> str:
    """`17:22` today, `Monday 09:00` after that."""
    at, today = _dt.datetime.fromtimestamp(t), _dt.datetime.fromtimestamp(now)
    return at.strftime("%H:%M") if at.date() == today.date() else at.strftime("%A %H:%M")


def _minutes(seconds: float) -> str:
    n = max(1, round(seconds / 60))
    return f"{n} minute{'s' if n != 1 else ''}"


# ── the answer ───────────────────────────────────────────────────────────────

def judge(b: dict, now: float, until: float, *, timers: list[dict] = (), test: dict | None = None,
          changed: list[dict] = (), parts: list[dict] = ()) -> dict:
    """The answer and its reasons, from a brief (with its cluster checks), the undo timers, a running test and the rollouts
    of the last minutes. Pure: everything it goes by is passed in."""
    from .checkup import what_was_missed
    from .hello import things

    back, metrics = _when(until, now), bool((b.get("sources") or {}).get("prometheus"))
    first = {h["ref"]: h for h in b.get("heading") or []}
    stay, known = [], []
    for t in things(b):
        if t["severity"] == "broken":
            stay.append(t)
        elif t["id"].startswith("heading|"):
            h = first[t["id"].split("|")[1]]
            if h["earliest"] < until:
                sure = "will reach" if h["at"] < until else "may reach"
                what = "its memory limit" if h["kind"] == "memory" else "the end of its volume"
                stay.append({**t, "title": f"{h['ref']} {sure} {what} around {_when(h['at'], now)}",
                             "why": f"at the earliest {_when(h['earliest'], now)}, and you are back {back}"})
        elif t["severity"] == "at_risk":
            known.append(t["title"])
    fresh = sorted((c for c in changed if 0 <= now - c["at"] < SETTLE), key=lambda c: -c["at"])
    newest = {f"{c['namespace']}/{c['deployment']}": c["at"] for c in sorted(changed, key=lambda c: c["at"])}
    again = [c for c in b.get("casualties") or [] if not c["still_dying"] and c.get("deaths", 0) >= 2 and c["cause"] in ("OOMKilled", "Crash")
             and (not c.get("last") or newest.get(c["ref"], 0) < c["last"])]  # it died more than once, and no new version came after
    fresh = [c for i, c in enumerate(fresh) if c["deployment"] not in {f["deployment"] for f in fresh[:i] if f["namespace"] == c["namespace"]}]
    meanwhile = []
    for t in timers:
        what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in t["changes"]) or "a change"
        if t["left"] <= 0:
            meanwhile.append({"text": f"{what} is past its undo time", "command": f"sniffdog try undo {t['id']}"})
        elif now + t["left"] < until:
            where = "" if t["cluster_timer"] else ", if the terminal it was made in stays open"
            meanwhile.append({"text": f"{what} is undone at {_when(now + t['left'], now)} unless you keep it{where}",
                              "command": f"sniffdog try keep {t['id']}"})
    for p in parts:  # a change that helped on some pods, and waits there to be shipped
        if now < p["until"] < until:
            meanwhile.append({"text": f"{p['pods']} of {p['where']} {'goes' if p['size'] == 1 else 'go'} back at {_when(p['until'], now)} "
                                      f"unless you ship the fix that {'was proven' if p['proven'] else 'looked better'} there",
                              "command": f"sniffdog referee promote {p['id']}"})
    if test and not test.get("ended"):
        meanwhile.append({"text": f"the test on {test['workload']} goes on; its verdict will be here", "command": ""})
    for f in b.get("fixes") or []:
        if f.get("state") == "waiting":
            meanwhile.append({"text": f"{f['ref']}: your fix is {f['sentence']}", "command": ""})
    cluster = b.get("cluster") or {}
    ran = sum((cluster.get("checked") or {}).values())
    missed, too_much = what_was_missed(cluster)
    unseen = _unseen(b, now, until, metrics, missed, ran)
    blind = bool(cluster.get("error")) or not ran or too_much or any("no permission" in n for n in b.get("notes") or [])
    answer = STAY if stay else UNSURE if blind else WAIT if fresh else GO
    return {"answer": answer, "sentence": _sentence(answer, stay, fresh, again, now, back, len(missed)),
            "again": [{"ref": c["ref"], "headline": c["headline"], "command": c.get("next_step") or "",
                       "unchanged": bool(c.get("last")) and c.get("kind", "Deployment") == "Deployment"} for c in again], "until": until, "back": back,
            "stay": stay, "fresh": [{"ref": f"{c['namespace']}/{c['deployment']}", "at": c["at"], "words": c.get("words") or []} for c in fresh],
            "again_at": max(c["at"] for c in fresh) + SETTLE if fresh else None, "meanwhile": meanwhile, "known": known,
            "unseen": unseen, "checkable": metrics}


def _sentence(answer: str, stay: list, fresh: list, again: list, now: float, back: str, missed: int = 0) -> str:
    if answer == STAY:
        n = len(stay)
        return f"Not yet. {'One thing' if n == 1 else f'{n} things'} will not wait until {back}."
    if answer == UNSURE:
        return "I can't tell. Too much of this cluster could not be read."
    if answer == WAIT:
        c = fresh[0]
        return (f"Give it until {_when(c['at'] + SETTLE, now)}. {c['namespace']}/{c['deployment']} changed "
                f"{_minutes(now - c['at'])} ago.")
    if again:
        more = f" and {len(again) - 1} more" if len(again) > 1 else ""
        return f"You can go, but {again[0]['ref']}{more} may call you back."
    if missed:
        return f"Go, as far as I can see. Nothing in the part I could read needs you before {back}."
    return f"Go. Nothing I can see needs you before {back}."


def _unseen(b: dict, now: float, until: float, metrics: bool, missed: list[dict] = (), ran: int = 0) -> list[str]:
    """What this answer does not know, in the words of the person who is about to rely on it."""
    from backend.harness.forecast import HORIZON

    from .checkup import AREAS, without_rights

    out = []
    if missed:
        barred, rights = without_rights(list(missed))
        where = list(dict.fromkeys(AREAS[n["area"]] for n in missed if n not in barred))
        why = [*([rights.partition(": ")[2]] if rights else []), *([f"no answer about {', '.join(where)}"] if where else [])]
        out.append(f"{len(missed)} of {ran + len(missed)} checks could not be made: {'; '.join(why)}.")
    if not metrics:
        out.append("There is no Prometheus to read here, so nothing could be forecast.")
    elif now + HORIZON * 300 < until:
        out.append(f"The memory forecast reaches {_when(now + HORIZON * 300, now)}, not {_when(until, now)}.")
    if error := (b.get("cluster") or {}).get("error"):
        out.append(f"The cluster itself could not be checked: {error}")
    out += [n[0].upper() + n[1:] + "." for n in b.get("notes") or [] if "no permission" in n][:3]
    return out


# ── was it right? ────────────────────────────────────────────────────────────

def _file():
    from .backends import HOME

    return HOME / "bye.json"


def _key(context: str) -> str:
    return hashlib.sha256(context.encode()).hexdigest()[:16]  # no cluster name in a file about someone's evenings


def _read() -> dict:
    return files.read(_file())


def _write(context: str, row: dict) -> None:
    try:
        files.change(_file(), lambda kept: {**kept, _key(context): row})
    except OSError:
        pass  # a read-only home: it is said tonight and not checked tomorrow


def said(context: str, answer: dict, now: float) -> None:
    """Remember what was answered, so that it can be held against what happened."""
    row = _read().get(_key(context)) or {}
    _write(context, {"right": row.get("right", 0), "wrong": row.get("wrong", 0),
                     **({"at": now, "warned": [_key(c["ref"]) for c in answer["again"]]}
                        if answer["answer"] == GO and answer["checkable"] else {})})


def left_at(context: str, now: float) -> float | None:
    """When this person was told they could go, if they have been away since."""
    at = (_read().get(_key(context)) or {}).get("at")
    return at if isinstance(at, (int, float)) and now - at >= AWAY else None


def look_back(context: str, window: float, now: float) -> float:
    """How far a look has to reach to cover the whole time someone was away."""
    at = left_at(context, now)
    return max(window, min(now - at + 600, LONGEST)) if at else window


def verdict(context: str, b: dict, now: float) -> dict | None:
    """What became of the last "Go": {"right", "sentence"}, told once. None when there is nothing to say, or it can't be known."""
    at = left_at(context, now)
    if at is None:
        return None
    row = _read()[_key(context)]
    counts = {"right": row.get("right", 0), "wrong": row.get("wrong", 0)}
    if now - at > LONGEST:  # too long ago to check
        _write(context, counts)
        return None
    if not (b.get("sources") or {}).get("prometheus") or any("no permission" in n for n in b.get("notes") or []):
        return None  # it can't be known now: ask again at the next look
    left = _dt.datetime.fromtimestamp(at).strftime("%A at %H:%M")
    warned = set(row.get("warned") or [])
    died = [c for c in b.get("casualties") or [] if _key(c["ref"]) not in warned]
    bad = sorted((c for c in died if (c.get("last") or 0) > at), key=lambda c: max(at, c.get("first") or at))
    broken = [f for f in (b.get("cluster") or {}).get("findings") or [] if f["severity"] == "broken"]
    right = not bad and not broken
    if right and any(not c.get("last") for c in died):
        return None  # something died, and nothing says when: neither right nor wrong can be claimed
    counts["right" if right else "wrong"] += 1
    _write(context, counts)
    if right:
        said_ = f"On {left} I said you could go. Nothing {'else ' if warned else ''}needed you while you were away."
    elif bad:
        more = f", and {len(bad) - 1} more" if len(bad) > 1 else ""
        said_ = f"On {left} I said you could go. I was wrong: {bad[0]['ref']} {bad[0]['headline']}{more}."
    else:
        said_ = f"On {left} I said you could go. I was wrong: {broken[0]['title']}."
    total = counts["right"] + counts["wrong"]
    return {"right": right, "sentence": said_, "count": f"right {counts['right']} of {total} times" if total > 1 else ""}


# ── on the screen ────────────────────────────────────────────────────────────

TONES = {GO: "ok", WAIT: "at_risk", STAY: "broken", UNSURE: "unknown"}


def show(con, a: dict) -> None:
    from .looks import AMBER, GREEN, TONE, _to_copy, card, line

    fg, _, sign = TONE[TONES[a["answer"]]]
    con.print()
    con.print(Text.assemble((f"  {sign} ", f"bold {fg}"), (a["sentence"], "bold")))
    con.print()
    if a["stay"]:
        card(con, a["stay"][0])
        for t in a["stay"][1:4]:
            line(con, t)
        if len(a["stay"]) > 4:
            con.print(f"   [muted]  and {len(a['stay']) - 4} more[/]")
        con.print()
    elif a["answer"] == WAIT:
        for f in a["fresh"][:3]:
            what = f"  [muted]{escape(', '.join(f['words'][:3]))}[/]" if f["words"] else ""
            con.print(f"    [{AMBER}]▲[/] {escape(f['ref'])}{what}")
        con.print(f"    [muted]nothing is wrong with it so far. Look again at {_when(a['again_at'], time.time())}: sniffdog bye[/]\n")
    for c in a["again"][:3]:
        con.print(f"    [{AMBER}]▲[/] {escape(c['ref'])}  {escape(c['headline'])} in the last day{', and no new version since' if c['unchanged'] else ''}")
        if c["command"]:
            con.print(f"      [{GREEN}]$ {escape(_to_copy(c['command']))}[/]")
    if a["again"]:
        con.print()
    if a["meanwhile"]:
        con.print("  [muted]while you are away[/]")
        for m in a["meanwhile"][:5]:
            con.print(f"    · {escape(m['text'])}")
            if m["command"]:
                con.print(f"      [{GREEN}]$ {escape(_to_copy(m['command']))}[/]")
        con.print()
    if a["known"]:
        more = f", and {len(a['known']) - 1} more" if len(a["known"]) > 1 else ""
        con.print(f"  [muted]it can wait:[/] {escape(a['known'][0])}{more}")
    for u in a["unseen"]:
        con.print(f"  [muted]{escape(u)}[/]")
    if a["answer"] == GO and a["checkable"]:
        con.print("  [muted]When you are back, sniffdog says whether this was right.[/]")
    con.print()


def parts_waiting(now: float) -> list[dict]:
    """Changes that helped on some of a workload's own pods and wait there to be shipped, from this machine's records."""
    from . import guard_context as C
    from . import names

    out = []
    for row in C._rows(C._memory_path(), "SELECT s.id, s.namespace, s.deployment, a.detail, a.evidence FROM referee_submissions s "
                                         "JOIN attempts a ON a.id = s.contract_id WHERE s.promotion IS NULL AND a.detail LIKE ?",
                       ('%"state": "held"%',)):
        part = C._json(row["detail"], {}).get("part") or {}
        if part.get("state") == "held" and float(part.get("until") or 0) > now:
            named = part.get("changed") or []
            pods = ", ".join(named) if 0 < len(named) <= 3 else f"{part['size']} of the {part['of']} pods"
            out.append({"id": row["id"], "where": names.where(row["namespace"], row["deployment"]), "pods": pods, "size": part["size"],
                        "until": float(part["until"]), "proven": row["evidence"] == "causal"})
    return out


def tell_verdict(con, v: dict | None) -> None:
    from .looks import GREEN

    if v:
        mark = f"[bold {GREEN}]✓[/]" if v["right"] else "[bad]✗[/]"
        con.print(f"  {mark} {escape(v['sentence'])}" + (f"  [muted]{v['count']}[/]" if v["count"] else "") + "\n")


# ── from the cluster ─────────────────────────────────────────────────────────

def _changes(rows: list[dict], replicasets: list[dict]) -> list[dict]:
    """The rollouts as someone who looks now would tell them: a version that was put back is not what runs."""
    live: dict[tuple, tuple[int, str]] = {}
    for rs in replicasets:
        meta = rs.get("metadata") or {}
        owner = next((r.get("name") for r in meta.get("ownerReferences") or [] if r.get("kind") == "Deployment"), "")
        rev = str((meta.get("annotations") or {}).get("deployment.kubernetes.io/revision") or "")
        if owner and rev.isdigit():
            key = (meta.get("namespace", ""), owner)
            live[key] = max(live.get(key, (0, "")), (int(rev), str(meta.get("name", "")).removeprefix(owner + "-")))
    out = []
    for r in rows:
        runs = live.get((r["namespace"], r["deployment"]), (0, r["hash"]))[1]
        words = r["words"] if r["previous_hash"] else []  # no older version on record: nothing to compare it with
        out.append({**r, "words": words if runs == r["hash"] else [*words, "put back since"]})
    return out


def answer(b: dict, evidence: Any, now: float, until: float) -> dict:
    """judge(), with what this machine and the cluster know about changes under way."""
    from . import alibi, race
    from .brief_cli import on_timer

    try:
        changed = _changes(alibi.rollouts(evidence.replicasets, now - 86400), evidence.replicasets) if evidence is not None else []
    except Exception:  # noqa: BLE001 - rollout history is extra; the brief has already said when it could not be read
        changed = []
    try:
        test = race.current(now, linger=0)
    except Exception:  # noqa: BLE001
        test = None
    return judge(b, now, until, timers=on_timer(now), test=test, changed=changed, parts=parts_waiting(now))
