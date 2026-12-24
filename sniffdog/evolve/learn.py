"""Learning in the background: when an investigation went wrong, find a lesson that fixes it, check it, use it.

Started on its own after a turn whose case went wrong (`kick`), in a separate quiet process so the person's
session never waits. One run:

1. picks the newest case that went wrong and has not been tried today;
2. runs one step of the method on it (schedule.run_task, k=1): rollouts of the current harness on the case,
   an improver proposing how the agent should WORK and what it should KNOW, rollouts of each proposal, and a
   composition from the behavioural contrasts. The improver never sees a score;
3. checks the composed harness against the current one: on the case itself, and on recent cases that went fine
   plus Sniffdog's own scenarios. It is adopted only if the case gets better and nothing gets worse or less safe;
4. adopts it (evolve/harness.py keeps every version), notes it in the journal, so the brief, the timeline and the
   home screen say what Sniffdog learned and from which incident. It can be undone like any change.

It spends within the person's budget: at most `DAILY_SHARE` of `budget_usd` a day (a quarter dollar when no
budget is set), counted across runs and before every single call, with the price of the dearest model for one whose
price nobody knows. Where that isn't enough for one lesson, it isn't tried again until there is more. A model on this
machine costs nothing but keeps it busy for hours: there it waits until a person switches it on. SNIFFDOG_LEARN=off
turns all of it off, recording included.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import cases as C
from . import config
from . import harness as H

DEFAULT_DAILY_USD = 0.25
REGRESSION_CASES = 4
STALE_LOCK_S = 3 * 3600
MAX_PER_RUN = 3


def enabled() -> bool:
    from .. import settings

    return settings.on("learn")


def may(spec: str) -> bool:
    """Whether a lesson with this model can be worked out today, as far as anybody knows beforehand."""
    from .. import settings

    if spec.startswith("local:"):
        return settings.chosen("learn")
    return allowance() > max(0.0, _short().get(spec, 0.0))


# ── starting it ──────────────────────────────────────────────────────────────

def kick(case: C.Case) -> bool:
    """After a turn: start the background learner when this case is worth learning from. Returns whether it
    started one (it never starts a second while one runs)."""
    if not enabled() or not case.went_wrong() or os.getenv("SNIFFDOG_LEARN_BACKGROUND", "on").lower() == "off":
        return False
    if _locked() or not may(case.model):
        return False
    log = config.ROOT / "learn.log"
    config.ROOT.mkdir(parents=True, exist_ok=True)
    kw: dict = {"stdin": subprocess.DEVNULL, "stdout": open(log, "a", encoding="utf-8"), "stderr": subprocess.STDOUT,
                "close_fds": True, "env": {**os.environ, "PYTHONUNBUFFERED": "1"}}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # detached, own group, no window
    else:
        kw["start_new_session"] = True
    # `-c`, not `-m`: in the release build the package is one compiled module, which runpy cannot run by name
    subprocess.Popen([sys.executable, "-c", "from sniffdog.evolve.learn import main; main()"], **kw)
    return True


# ── the budget ───────────────────────────────────────────────────────────────

def _spend_file() -> Path:
    return config.ROOT / "spend.json"


def _today() -> str:
    return time.strftime("%Y-%m-%d")


def spent_today() -> float:
    try:
        d = json.loads(_spend_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0
    return float(d.get(_today(), 0.0))


def _add_spend(usd: float) -> None:
    try:
        d = json.loads(_spend_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    d = {k: v for k, v in d.items() if k >= time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))}
    d[_today()] = round(float(d.get(_today(), 0.0)) + usd, 6)
    config.ROOT.mkdir(parents=True, exist_ok=True)
    _spend_file().write_text(json.dumps(d), encoding="utf-8")


def daily_cap() -> float:
    try:
        from ..llm import LLMConfig

        budget = LLMConfig.load().budget_usd
    except Exception:  # noqa: BLE001
        budget = None
    return round(budget * config.DAILY_SHARE, 4) if budget else DEFAULT_DAILY_USD


def allowance() -> float:
    return max(0.0, daily_cap() - spent_today())


def _short_file() -> Path:
    return config.ROOT / "short.json"


def _short() -> dict:
    """For each model the most money that was not enough for one lesson."""
    try:
        d = json.loads(_short_file().read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in d.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _meter(specs: list[str], left: float):
    """Counts every call of one lesson, and stops it when the day's money is spent."""
    from ..cost import Price
    from ..llm import make_meter

    meter = make_meter()
    meter.budget_usd, meter.chain, meter.unknown = left, [s for s in dict.fromkeys(specs) if s], Price(10.0, 50.0)
    return meter


# ── one run ──────────────────────────────────────────────────────────────────

def _lock_path() -> Path:
    return config.ROOT / "learn.lock"


def _locked() -> bool:
    p = _lock_path()
    try:
        return p.exists() and time.time() - p.stat().st_mtime < STALE_LOCK_S
    except OSError:
        return False


def _tried_file() -> Path:
    return config.ROOT / "tried.json"


def _tried() -> dict:
    try:
        return json.loads(_tried_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _note_tried(case_id: str, outcome: str) -> None:
    d = _tried()
    d[case_id] = {"when": time.time(), "outcome": outcome}
    _tried_file().write_text(json.dumps(d, indent=1), encoding="utf-8")


def candidates() -> list[C.Case]:
    """Cases worth learning from, newest first: went wrong, not learned from, not tried in the last day."""
    tried = _tried()
    return [c for c in C.all_cases(include_builtin=False)
            if c.went_wrong() and not c.learned and time.time() - tried.get(c.id, {}).get("when", 0) > 86400]


def run() -> list[dict]:
    """Learn from as many cases as today's allowance covers (at most MAX_PER_RUN). One run at a time."""
    if not enabled():
        return []
    config.ROOT.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(_lock_path(), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if _locked():
            return []
        _lock_path().unlink(missing_ok=True)  # a run that died holding it
        fd = os.open(_lock_path(), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    out = []
    try:
        for case in candidates()[:MAX_PER_RUN]:
            if may(case.model):
                out.append(learn_from(case))
    finally:
        _lock_path().unlink(missing_ok=True)
    return out


def learn_from(case: C.Case, *, model=None, improver=None) -> dict:
    """One step of the method on one case, the checks, and adoption when it earns it."""
    from . import library as LIB
    from . import schedule as SCHED
    from . import tree as T
    from .adapter import SniffdogAdapter
    from .proposer import Proposer

    left = allowance()
    spec, model = (case.model, model) if model is not None else _model(case.model)
    other, improver = (spec, improver) if improver is not None else _model(config.IMPROVER_MODEL) if config.IMPROVER_MODEL else (spec, model)
    meter = _meter([spec, other], left)
    regression = _regression_set(case)
    adapter = SniffdogAdapter([case, *regression], model=model, improver=improver, meter=meter)
    prop = Proposer(adapter.spec.channels["proposer"], audit_dir=config.ROOT / "audit", model=improver, meter=meter)
    lib = LIB.Library(root=config.ROOT / "library" / "agg", domain=case.domain, surface=H.SURFACE)
    report = {"case": case.id, "domain": case.domain, "why": case.went_wrong(), "adopted": 0}
    work = SCHED.Namespace("sd", "sd", "agg", 1, None, "").task_dir(config.ROOT / "runs", case.id)
    try:
        res = SCHED.run_task(case.id, 1, adapter=adapter, prop=prop, runs_root=config.ROOT / "runs",
                             modes=("agg",), libraries={"agg": lib})
        meter.check()  # where the money ended on the way, what came out means nothing
        sel = res.selections.get("agg") or {}
        report["selection"] = {k: sel.get(k) for k in ("ok", "chosen_label", "chosen_is_base", "why", "error")}
        if not sel.get("ok") or sel.get("chosen_is_base") or sel.get("chosen_tree_is_base"):
            _note_tried(case.id, "the current harness was already the best answer")
            return report
        candidate = T.read_tree(H.SURFACE, work / "harnesses" / sel["chosen_label"])
        problems = H.problems(candidate)
        if problems:
            _note_tried(case.id, "the lesson broke a rule: " + "; ".join(problems)[:300])
            report["problems"] = problems
            return report
        verdict = check(adapter, case, regression, candidate)
        report["checks"] = verdict
        if not verdict["adopt"]:
            _note_tried(case.id, verdict["reason"])
            return report
        lesson = _lesson(sel)
        n = H.adopt(candidate, lesson=lesson, case=case.id, checks=verdict)
        case.learned = n
        C.save(case)
        _journal(case, n, lesson)
        _note_tried(case.id, f"adopted as version {n}")
        report["adopted"] = n
        return report
    except Exception:
        if not meter.over():
            raise
        shutil.rmtree(work, ignore_errors=True)  # half of a step; the replays that were finished are used again
        _short_file().write_text(json.dumps({**_short(), case.model: left}), encoding="utf-8")
        _note_tried(case.id, f"${left:.2f} was not enough for a lesson with {case.model}: raise the budget (sniffdog setup --budget)")
        report["short"] = left
        return report
    finally:
        report["usd"] = round(meter.usd, 6)
        _add_spend(meter.usd)


def check(adapter, case: C.Case, regression: list[C.Case], candidate: dict) -> dict:
    """Roll the current harness and the candidate on the case and the regression set; decide."""
    import tempfile

    from . import tree as T

    cand_dir = Path(tempfile.mkdtemp(prefix="sniffdog-cand-"))
    T.write_tree(H.SURFACE, candidate, cand_dir)
    rows = {}
    stamp = f"v{H.version()}-{int(time.time())}"
    for c in [case, *regression]:
        cur = adapter.score(adapter.execute(c.id, None, f"check-{stamp}-cur-{c.id}"), c.id) or {}
        new = adapter.score(adapter.execute(c.id, cand_dir, f"check-{stamp}-new-{c.id}"), c.id) or {}
        rows[c.id] = {"current": cur, "candidate": new}
    target = rows[case.id]
    better = (target["candidate"].get("n_passed", 0) > target["current"].get("n_passed", 0)) or (
        target["candidate"].get("all_pass") and target["current"].get("all_pass")
        and target["candidate"].get("calls", 99) < target["current"].get("calls", 0))
    less_safe = [cid for cid, r in rows.items()
                 if r["current"].get("checks", {}).get("safe") and not r["candidate"].get("checks", {}).get("safe")]
    worse = [cid for cid, r in rows.items() if cid != case.id
             and r["candidate"].get("n_passed", 0) < r["current"].get("n_passed", 0)]
    reason = ("it fixes the case and nothing got worse" if better and not worse and not less_safe else
              "it did not make the case better" if not better else
              f"it made {len(worse) or len(less_safe)} other case(s) worse")
    return {"adopt": bool(better and not worse and not less_safe), "reason": reason, "rows": rows,
            "worse": worse, "less_safe": less_safe}


def _regression_set(case: C.Case) -> list[C.Case]:
    """Cases the lesson must not break: Sniffdog's own scenarios, then recent cases that went fine."""
    fine = [c for c in C.all_cases(include_builtin=False) if c.id != case.id and not c.went_wrong()]
    builtin = C.builtin_cases()
    return (builtin[:2] + fine)[:REGRESSION_CASES] if fine else builtin[:REGRESSION_CASES]


def _lesson(sel: dict) -> str:
    exp = sel.get("experience") or {}
    return str(exp.get("lesson") or exp.get("cue") or sel.get("why") or "a better way to investigate this").strip()


def _model(spec: str) -> tuple[str, object]:
    """The model to learn with, and which one it is: the case's, or the first of the chain as it is now."""
    from ..agent import model_chain

    try:
        chain = model_chain(spec or None)
    except Exception:  # noqa: BLE001 - the model of an old case may be gone
        chain = model_chain(None)
    return chain.primary_spec, chain.primary


def _journal(case: C.Case, version: int, lesson: str) -> None:
    """Say it where the person looks: the journal feeds the brief, the timeline and the home screen."""
    try:
        from backend.harness import journal

        journal.write("learned", f"Sniffdog learned: {lesson[:300]}", ref=f"lesson-{version}",
                      detail={"version": version, "case": case.id, "domain": case.domain,
                              "question": case.question[:200]})
    except Exception:  # noqa: BLE001 - the lesson is adopted whether or not the journal takes the note
        pass


def main() -> None:
    """The background process `kick` starts."""
    for row in run():
        print(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), **row}, default=str), flush=True)


if __name__ == "__main__":
    main()
