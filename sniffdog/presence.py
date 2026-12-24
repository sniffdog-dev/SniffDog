"""The person at the keyboard: when they were last here, what they missed, and how they are at this hour.

* **Since you last looked.** Every prompt leaves a mark: the person was here. When they come back after an hour or more, the
  session opens with what happened to production *since then*, like unread messages: not "the last 24 hours", but theirs.
* **Night mode.** Somebody who touches a cluster at 03:12 was probably asleep at 03:05. From that moment the agent is asked to
  be short, calm and one step at a time, and to say first whether it can wait until morning.
* **The morning after.** What they did half asleep is told to them the next day, with what they left running.
* ``pulse``: the state of all this in one small answer, for the pane and the status line.

Read from this machine's own files with the standard library, because it runs when a session starts. Nothing here is sent
anywhere, on a team either: when somebody was awake is their business.
"""

from __future__ import annotations

import os
import time

from . import guard_context as C
from . import names as names_of

AWAY = 3600.0  # away for this long: worth telling what they missed
NIGHT = range(0, 6)  # local hours
SITTING = 5400.0  # prompts this close together are one night's work
CALM = """\
It is {clock} where the person is: they may have been woken for this. Until they say otherwise:
- At most three short lines per answer. No headings, no lists of options, no background.
- Say first whether users are affected right now, and whether it can wait until morning. If it can, say so plainly and let them
  go back to bed.
- One step at a time, then wait. Name the cluster and namespace in every command: tired people run things in the wrong place.
- Prefer what safely buys time (an undo timer, the previous version) to finding the root cause now. Write the root-cause
  question down for the morning instead.
- Be kind and plain. No jokes, no alarm."""


def _path(name: str) -> str:
    return os.path.join(C.home(), name)


def _clock(t: float, now: float | None = None) -> str:
    far = (now or time.time()) - t > 20 * 3600
    return time.strftime("%a %H:%M" if far else "%H:%M", time.localtime(t))


def _ago(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds < 5400 else f"{seconds / 3600:.0f} hours" if seconds < 172800 else \
        f"{seconds / 86400:.0f} days"


def night_mode_on() -> bool:
    from . import settings

    return settings.on("night")


# ── being here ───────────────────────────────────────────────────────────────

def here(now: float | None = None) -> None:
    """The person just wrote something."""
    now = now or time.time()
    state = C.State(_path("person.json"))
    if not state.seen("here", within=30, now=now):
        state.mark("here", now)


def last_here() -> float | None:
    at = C._read("person.json").get("here")
    return float(at) if isinstance(at, (int, float)) else None


def night_touch(state: C.State, now: float | None = None) -> str:
    """The first time a session touches a cluster in the small hours: how to talk to somebody who was just woken. The
    sitting is remembered, for the morning."""
    now = now or time.time()
    if time.localtime(now).tm_hour not in NIGHT:
        return ""
    sittings = [s for s in C._read("nights.json").get("sittings") or [] if isinstance(s, dict)]
    if sittings and now - float(sittings[-1].get("to") or 0) <= SITTING:
        if now - sittings[-1]["to"] >= 30:
            sittings[-1]["to"] = now
            _save_nights(sittings)
    else:
        _save_nights(sittings + [{"from": now, "to": now, "told": False}])
    if not night_mode_on() or state.seen("night"):
        return ""
    state.mark("night", now)
    return CALM.format(clock=_clock(now, now))


def _save_nights(sittings: list[dict]) -> None:
    from .race import _write

    _write(_path("nights.json"), {"sittings": sittings[-200:]})


# ── what happened meanwhile ──────────────────────────────────────────────────

def _blackbox() -> str:
    return _path(os.path.join("blackbox", "blackbox.sqlite3"))


def deaths(since: float, until: float) -> list[dict]:
    """Recorded deaths in a window, per workload, most first."""
    by: dict[str, dict] = {}
    for r in C._rows(_blackbox(), "SELECT namespace, workload, pod, reason, COALESCE(finished, recorded) AS at FROM deaths "
                                  "WHERE COALESCE(finished, recorded) BETWEEN ? AND ? ORDER BY at", (since, until)):
        ref = f"{r['namespace']}/{r['workload'] or workload_name(r['pod'])}"
        d = by.setdefault(ref, {"ref": ref, "times": 0, "how": {}, "first": r["at"], "last": r["at"]})
        d["times"] += 1
        d["last"] = r["at"]
        d["how"][r["reason"] or "died"] = d["how"].get(r["reason"] or "died", 0) + 1
    return sorted(by.values(), key=lambda d: -d["times"])


def workload_name(pod: str) -> str:
    from .guard import workload_of_pod

    return workload_of_pod(pod) or pod


def recorder_covers(since: float, now: float) -> bool:
    """Did the recorder (`sniffdog brief --live`) see the cluster through this whole window, without a pause of a quarter of an
    hour? Only then is "nothing died" something to say."""
    seen = since
    for r in C._rows(_blackbox(), "SELECT start, until FROM watched WHERE until >= ? ORDER BY start", (since,)):
        if r["start"] - seen > 900:
            return False
        seen = max(seen, r["until"])
    return seen > since and now - seen < 900


def recorded_changes(since: float, until: float) -> list[dict]:
    """What Sniffdog did or saw done in a window: changes on a timer, tests approved, tunes (the journal)."""
    return [{"at": r["at"], "words": r["words"], "where": "/".join(x for x in (r["namespace"], r["workload"]) if x),
             "by": r["author"] or ""} for r in C._rows(
        _path("journal.sqlite3"), "SELECT at, kind, namespace, workload, words, author FROM events WHERE at BETWEEN ? AND ? "
                                  "AND kind NOT LIKE 'team.%' ORDER BY at DESC LIMIT 40", (since, until))]


def missed(since: float, now: float | None = None) -> dict:
    """Production since a moment, from this machine's records."""
    now = now or time.time()
    done = [s for s in C.known(C.submissions, C.FINISHED, 0.0, 60) if since <= (s.get("finished_at") or 0) <= now]
    return {"since": since, "away": _ago(now - since), "deaths": C.known(deaths, since, now),
            "verdicts": [{"id": s["id"], "where": f"{s['namespace']}/{s['deployment']}", "what": s["what"],
                          "result": s.get("words") or C.outcome_words(s["status"]), "by": s["agent"]} for s in done],
            "changes": C.known(recorded_changes, since, now), "watched": recorder_covers(since, now)}


def _missed_lines(m: dict, now: float) -> list[str]:
    lines = [f"- {d['ref']} went down {d['times']} time{'' if d['times'] == 1 else 's'} ({', '.join(d['how'])}), "
             f"{_clock(d['first'], now)} to {_clock(d['last'], now)}" for d in m["deaths"][:5]]
    lines += [f"- {_clock(c['at'], now)} {c['where']}: {C._short(c['words'], 140)}" + (f" (@{c['by']})" if c["by"] else "")
              for c in m["changes"][:6]]
    return lines


def welcome_back(now: float | None = None) -> list[str]:
    """For the start of a session: the morning after, then what the person missed. [] when there is nothing to say."""
    now = now or time.time()
    out, last = [], last_here()
    out += C.known(_morning_after, now)
    if last is None or now - last < AWAY or now - last > 14 * 86400:
        return out
    m = missed(last, now)
    lines = _missed_lines(m, now)
    when = f"{_clock(last, now)}, {m['away']} ago"
    if lines:
        out += [f"Since the person was last here ({when}):"] + lines + [
            "If their first message leaves room for it, open with this in two or three lines, what matters most first. If they "
            "came with something urgent, answer that first."]
    elif m["watched"]:
        out.append(f"Since the person was last here ({when}) nothing died and nothing was changed; the recorder was watching the "
                   "whole time. Worth one short line.")
    return out


def _morning_after(now: float) -> list[str]:
    """What somebody did in the small hours, told the next time they sit down in daylight."""
    if time.localtime(now).tm_hour in NIGHT:
        return []
    sittings = [s for s in C._read("nights.json").get("sittings") or [] if isinstance(s, dict)]
    fresh = [s for s in sittings if not s.get("told") and 0 < now - float(s.get("to") or 0) < 20 * 3600]
    if not fresh:
        return []
    start, end = float(fresh[0]["from"]), float(fresh[-1]["to"])
    for s in fresh:
        s["told"] = True
    _save_nights(sittings)
    did = [f"- {_clock(c['at'], now)} {c['where']}: {C._short(c['words'], 140)}" for c in reversed(C.known(recorded_changes, start - 60, end + 900))]
    minutes = max(1, round((end - start) / 60))
    out = [f"The person was up last night from {_clock(start, now)} to {_clock(end, now)} ({minutes} min) working on a cluster. They may not "
           "remember it well. Tell them first, kindly and in a few lines, what they did and what is still open:"]
    out += did or ["- nothing was changed through Sniffdog; they were looking"]
    for t in C.known(C.timers, None, None, now):
        out.append(f"- still on an undo timer: {t['id']} ({C._short(t['command'], 80)}), {C._left(t['left'])}")
    return out


# ── the pulse ────────────────────────────────────────────────────────────────

def _shown(r: dict | None, team: dict) -> dict | None:
    """A race as the pane draws it. What others called stays hidden until the person has made their own call, or calls
    have closed: no peeking."""
    from . import race

    if not r:
        return None
    cid = r.get("cid") or r["id"]
    calls = [{"who": s["who"], "works": s["works"]} for s in C.known(race.shots_on, r["id"])]
    names = {c["who"] for c in calls}
    theirs = (team.get("calls") or {}).get(cid) if isinstance(team.get("calls"), dict) else None
    calls += [{"who": c.get("by"), "works": c.get("works")} for c in C._rows_of(theirs) if c.get("by") not in names
              and c.get("by") != team.get("handle")]
    is_open = race.calls_open(r)
    if is_open and race.YOU not in names:
        calls = [{**c, "works": None} for c in calls]
    points, verdict = r.get("points") or [], r.get("verdict")
    if verdict and not verdict.get("words"):
        verdict = {**verdict, "words": C.OUTCOME_WORDS.get(verdict.get("outcome"), "The test stopped without a verdict")}
    keep = max(1, -(-len(points) // 160))
    return {**{k: r.get(k) for k in ("id", "workload", "what", "metric", "wants", "phase", "started", "ended", "by")}, "verdict": verdict,
            "points": points[::keep], "readings": max(len(points), int(r.get("readings") or 0)), "calls": calls, "open": is_open, "called": race.YOU in names,
            "watched": r.get("watched") or {}, "how_it_went": C.known(race.how_it_went, r["id"])}


def pulse(now: float | None = None) -> dict:
    """Everything the pane and the status line draw, from files alone, in one answer. ``again``: when to ask next."""
    from . import race

    now = now or time.time()
    play = C._read("team-play.json")
    mine = (C.known(lambda: [race.current(now)]) or [None])[0]
    theirs = [r for r in C.known(race.team_races, now) if r.get("id")]
    r = mine if mine and not mine.get("ended") else next((t for t in theirs if not t.get("verdict")), None) or mine or \
        next(iter(theirs), None)
    live = C.live(now)
    pending = live.get("pending") if isinstance(live.get("pending"), dict) else {}
    sent = C.known(C.submissions, ("awaiting_approval",), now - 7 * 86400, 5)
    waiting = [{"id": s["id"], "where": names_of.where(s["namespace"], s["deployment"]), "what": s["what"]} for s in sent]
    fresh = any(now - s["created_at"] < 900 for s in sent)  # its test may start any moment; one that waits since yesterday can wait
    timers = [{"id": t["id"], "left": round(t["left"]), "where": f"{t['namespace']}/{', '.join(t['names'][:2])}",
               "what": C._short(t["command"], 70)} for t in C.known(C.timers, None, None, now)][:4]
    going = bool(r and not r.get("ended") and not r.get("verdict"))
    return {"at": now, "cluster": C.current_context(), "race": _shown(r, play), "waiting": waiting, "timers": timers,
            "standings": (C._rows_of(play.get("standings")) or C.known(race.standings))[:5],
            "died": C.known(deaths, now - 3600, now)[:4], "watched": recorder_covers(now - 3600, now),
            "team": {"looking": [f"@{p.get('by')} on {p.get('namespace')}/{p.get('workload')}"
                                 for p in C._rows_of(live.get("looking"))][:4],
                     "signoffs": len(C._rows_of(pending.get("signoffs"))), "questions": len(C._rows_of(pending.get("questions"))),
                     "rooms": len(C._rows_of(pending.get("rooms")))} if live else None,
            "again": 4 if going else 12 if fresh or timers else 60}
