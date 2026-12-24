"""Watching a test as it happens, and calling your shot before it does.

A fix's test is a race between two copies of a workload on the same traffic: one with the fix, one without. While it runs,
every reading the judge takes of either copy is also written to a small file (``~/.sniffdog/races/<submission>.json``), so
that a pane beside the chat can draw both lines as they move. The file is for looking: the verdict never reads it, and a
test goes on exactly the same when it cannot be written.

**Calling your shot.** Before the test, the person can say whether they think the fix will work, and the agent says how sure
it is. When the verdict comes, both are settled. After a while everyone knows how good their instinct is, the agent included:
it is told how often it was right the last times it was this sure.
"""

from __future__ import annotations

import contextlib
import json
import os
import time

from . import guard_context as C

YOU = "you"  # the person on this machine
REAL = ("causal", "canary")  # a simulated test settles no call
OPEN_POINTS = 12  # calls close after a minute of readings: after that it is reading the chart, not calling it
KEEP_RACES, KEEP_SHOTS = 20, 500
MAX_POINTS = 400
WORKS, FAILS = "It will work", "It won't"
SETTLED = {"confirmed": True, "refuted": False, "aborted": False}  # an unclear verdict settles nothing


def _folder() -> str:
    return os.path.join(C.home(), "races")


def _write(path: str, data) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, default=str)
        os.replace(tmp, path)
    except OSError:
        pass


class _Tap:
    """The test's metrics source, with each reading of either copy noted on the way."""

    def __init__(self, source, race: "Race") -> None:
        self._source, self._race = source, race

    def __getattr__(self, name):
        return getattr(self._source, name)

    async def read(self, entity, metric):
        value = await self._source.read(entity, metric)
        self._race.reading(entity, metric, value)
        return value


class Race:
    def __init__(self, sid: str, contract: dict, now=time.time) -> None:
        self._file = os.path.join(_folder(), f"{sid}.json")
        action = next((a for a in contract.get("actions") or [] if a.get("kind") != "notify"), {})
        claim = (contract.get("expectations") or [{}])[0] or {}
        self._now, self._arms, self._row, self._pods = now, {}, {}, {}
        self.data = {"id": sid, "cid": contract.get("id") or sid, "workload": f"{action.get('namespace')}/{action.get('target')}", "what": C.change_words(contract),
                     "metric": claim.get("metric") or "", "wants": "up" if claim.get("comparator") in ("rise_pct", "gt", "ge") else "down",
                     "at_least": claim.get("value"), "within": claim.get("within_seconds"), "started": now(), "phase": "starting",
                     "points": [], "watched": {}, "verdict": None}
        self.save()

    def save(self) -> None:
        self.data["at"] = self._now()
        _write(self._file, self.data)

    def event(self, event: dict) -> None:
        """The test's own progress events (``FixHarness.subscribe``)."""
        kind, meta = event.get("type"), event.get("metadata") or {}
        if kind == "canary_started":
            arms = meta.get("arms") or {}
            self._arms = {(arms.get(role) or {}).get("entity"): side for role, side in (("treatment", "fix"), ("control", "same"))}
            self.data["phase"] = "copies are starting"
        elif kind == "part_started":  # some of the workload's own pods take the change, where a copy would do harm
            self.data.update(phase="pods are starting", part=True)
        elif kind == "canary_ready":
            for role, side in (("treatment", "fix"), ("control", "same")) if self.data.get("part") else ():
                arm = (meta.get("arms") or {}).get(role) or {}
                self._arms[arm.get("entity")] = side
                self._pods[side] = arm.get("pods") or 1
            self.data.update(phase="running", ready=self._now())
        elif kind == "canary_verdict":
            self.data["phase"] = "deciding"
        else:
            return
        self.save()

    def reading(self, entity: str, metric: str, value) -> None:
        side = self._arms.get(entity)
        if side is None or value is None:
            return
        if self._pods.get(side, 1) > 1:  # the two groups need not be of one size: what adds up is shown per pod
            from backend.harness.part_loop import SUMS

            value = value / self._pods[side] if metric in SUMS else value
        if metric != self.data["metric"]:
            self.data["watched"].setdefault(metric, {})[side] = round(float(value), 3)
            return
        if side == "fix" or not self._row:  # the copy with the fix is read first, then the unchanged one
            self._row = {"t": round(self._now() - self.data.get("ready", self.data["started"]), 1)}
        self._row[side] = round(float(value), 4)
        if "fix" in self._row and "same" in self._row:  # both copies read: one more step of the race
            points = self.data["points"]
            points.append(self._row)
            if len(points) > MAX_POINTS:  # keep the whole race, at half the detail
                self.data["points"] = points[::2]
            self._row = {}
            self.save()

    def finish(self, view: dict | None) -> None:
        if view and view.get("outcome") == "awaiting_approval":  # it never started
            with contextlib.suppress(OSError):
                os.remove(self._file)
            return
        if view and view.get("outcome") not in (None, "awaiting_approval", "running"):
            self.data.update(phase="done", ended=self._now(), verdict={
                k: view.get(k) for k in ("outcome", "words", "sentence", "effect_pct", "ci_pct", "evidence")})
            settle(self.data["id"], view["outcome"], view.get("evidence"))
        else:
            self.data.update(phase="stopped", ended=self._now())
        self.save()
        _prune()


def watch(harness, sid: str, contract: dict) -> Race | None:
    """Follow the test this harness is about to run. None (and no change to anything) when it cannot be followed."""
    try:
        if harness.metrics is None:
            return None
        race = Race(sid, contract)
        harness.subscribe(race.event)
        harness.metrics = _Tap(harness.metrics, race)
        return race
    except Exception:  # noqa: BLE001 - a test is never held up for its picture
        return None


@contextlib.contextmanager
def following(backend, sid: str):
    """While a submission is tested, its race is written down. Whatever happens here never touches the test."""
    race = None
    with contextlib.suppress(Exception):
        race = watch(backend.harness(), sid, backend.referee_contract(sid))
    try:
        yield
    finally:
        if race is not None:
            view = None
            with contextlib.suppress(Exception):
                view = backend.referee_view(sid)
            with contextlib.suppress(Exception):
                race.finish(view)


def standing(race: dict) -> str:
    """Where a running test is, in one line: for a client's progress bar. The latest readings, never a verdict."""
    points = race.get("points") or []
    what = str(race.get("metric") or "").replace("_", " ")
    if race.get("phase") in ("starting", "copies are starting"):
        return "the copies are starting"
    if race.get("phase") == "pods are starting":
        return "some of its pods restart, one after the other"
    if not points:
        return f"the {'pods' if race.get('part') else 'copies'} are up and warming up"
    last = points[-1]
    unit = "%" if race.get("metric") == "error_rate" else " ms" if str(race.get("metric")).endswith("latency") else ""
    return f"{what}: {last['fix']:.3g}{unit} with the fix, {last['same']:.3g}{unit} without (reading {len(points)})"


def _prune() -> None:
    try:
        files = sorted((e for e in os.scandir(_folder()) if e.name.endswith(".json")), key=lambda e: -e.stat().st_mtime)
        for e in files[KEEP_RACES:]:
            os.remove(e.path)
    except OSError:
        pass


def current(now: float | None = None, linger: float = 900) -> dict | None:
    """The race to show: one that is running, else one that ended in the last minutes."""
    now = now or time.time()
    best = None
    try:
        names = [n for n in os.listdir(_folder()) if n.endswith(".json")]
    except OSError:
        return None
    for name in names:
        r = C._read(os.path.join("races", name))
        ended = r.get("ended")
        if not r.get("id") or not isinstance(r.get("at"), (int, float)):
            continue
        if ended and now - ended > linger or not ended and now - r["at"] > 600:
            continue  # over a while ago, or its process is gone
        if best is None or (bool(ended), -r["at"]) < (bool(best.get("ended")), -best["at"]):
            best = r
    return best


# ── calling your shot ────────────────────────────────────────────────────────

def _shots() -> list[dict]:
    rows = C._read("shots.json").get("shots")
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _keep(rows: list[dict]) -> None:
    _write(os.path.join(C.home(), "shots.json"), {"shots": rows[-KEEP_SHOTS:]})


def calls_open(race: dict | None) -> bool:
    """Can one still call it? Until a minute of readings is on the chart."""
    return race is None or (not race.get("verdict") and race.get("phase") not in ("done", "stopped", "deciding")
                            and len(race.get("points") or []) < OPEN_POINTS)


def find(sid: str) -> dict | None:
    """A race by its submission or fix id: this machine's, or a teammate's."""
    mine = C._read(os.path.join("races", f"{sid}.json")) if sid.replace("_", "").isalnum() else {}
    return mine or next((r for r in team_races() if sid in (r.get("id"), r.get("cid"))), None)


def team_races(now: float | None = None) -> list[dict]:
    """Teammates' tests as their machines last showed them (``team-play.json``, kept fresh by the live link)."""
    data = C._read("team-play.json")
    fresh = (now or time.time()) - float(data.get("at") or 0) < 180
    return C._rows_of(data.get("races")) if fresh else []


def call(sid: str, who: str, works: bool, sure: float | None = None, cid: str = "") -> bool:
    """``who`` thinks this fix works (or not). Their last word counts, until calls close. False: too late."""
    race = find(sid)
    if not calls_open(race):
        return False
    rows = [r for r in _shots() if not (r.get("id") == sid and r.get("who") == who)]
    _keep(rows + [{"id": sid, "cid": cid or (race or {}).get("cid") or "", "who": who, "works": bool(works), "sure": sure,
                   "at": time.time(), "right": None}])
    return True


def unsent() -> list[dict]:
    return [r for r in _shots() if r.get("cid") and not r.get("sent")]


def sent(keys: set[tuple[str, str]]) -> None:
    rows = _shots()
    for r in rows:
        if (r.get("id"), r.get("who")) in keys:
            r["sent"] = True
    _keep(rows)


def settle(sid: str, outcome: str, evidence: str | None = None) -> None:
    truth = SETTLED.get(outcome) if evidence in REAL else None
    rows = _shots()
    for r in rows:
        if r.get("id") == sid and r.get("right") is None:
            r["right"] = None if truth is None else r.get("works") == truth
            r["void"] = truth is None
    _keep(rows)


def shots_on(sid: str) -> list[dict]:
    return [r for r in _shots() if r.get("id") == sid]


def record(who: str) -> dict:
    done = [r for r in _shots() if r.get("who") == who and isinstance(r.get("right"), bool)]
    return {"who": who, "called": len(done), "right": sum(r["right"] for r in done)}


def standings() -> list[dict]:
    rows = [record(w) for w in dict.fromkeys(str(r.get("who")) for r in _shots())]
    return sorted([r for r in rows if r["called"]], key=lambda r: (-r["right"] / r["called"], -r["called"]))


def how_it_went(sid: str) -> list[str]:
    """After the verdict: who called it, and how good their instinct has been. [] when nobody did."""
    out = []
    for s in shots_on(sid):
        if not isinstance(s.get("right"), bool):
            continue
        r = record(str(s["who"]))
        who = "You" if s["who"] == YOU else str(s["who"])
        sure = f" ({s['sure']:.0f}% sure)" if isinstance(s.get("sure"), (int, float)) and s["who"] != YOU else ""
        out.append(f"{who} said it {'would work' if s['works'] else 'would not work'}{sure}: {'right' if s['right'] else 'wrong'}. "
                   f"{r['right']} of {r['called']} so far.")
    return out


def mirror(who: str, sure: float | None) -> str:
    """What an agent should hear about its own confidence before it speaks: how often fixes it was about this sure of
    worked. "" until there are at least five such fixes to go by."""
    if sure is None:
        return ""
    near = [r for r in _shots() if r.get("who") == who and isinstance(r.get("right"), bool) and isinstance(r.get("sure"), (int, float))
            and abs(r["sure"] - sure) <= 15]
    if len(near) < 5:
        return ""
    worked = sum(r["right"] for r in near)
    return (f"The last {len(near)} times you were about {sure:.0f}% sure, the fix worked {worked} times. Tell the person how sure you "
            "are in the light of that.")
