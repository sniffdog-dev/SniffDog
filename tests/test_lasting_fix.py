"""A fix that looks good in a quiet hour and fails in the next rush: the size it proposes, the words of its verdict, and what
is said when the trouble comes back."""

import asyncio
import json
import time

import pytest

from backend.harness import casualties as C
from backend.harness import journal
from sniffdog import backtest

from .test_agent import backend, fake_cluster  # noqa: F401  (backend is a fixture)

# checkout as it was: about 207Mi of a 256Mi limit, killed when everybody came at once
KILLED = backtest.Life([205.0, 207.0, 207.0, 209.0, 207.0], 256, "oom")


# ── the size ─────────────────────────────────────────────────────────────────

def test_a_little_more_than_the_limit_it_died_at_is_too_small():
    r = backtest.replay([KILLED] * 3, 320, 60)
    verdict, says = backtest.sentence(r, 320, 256, 3)
    assert verdict == "too_small" and r["enough_mi"] == 384 and "at least 384Mi" in says


def test_enough_room_is_still_not_called_safe():
    verdict, says = backtest.sentence(backtest.replay([KILLED], 384, 60), 384, 256, 3)
    assert verdict == "unknown" and "next peak" in says and "only a test on a copy can tell" not in says


def test_dying_again_at_the_new_limit_asks_for_more():
    again = backtest.Life([207.0] * 5, 384, "oom")
    assert backtest.replay([KILLED, again], 400, 60)["enough_mi"] > 484


def propose(backend, monkeypatch, found, times=1):  # noqa: F811
    from sniffdog.agent import Session, build_tools

    sent = []
    monkeypatch.setattr(backend, "ensure_agent", lambda who: None)
    monkeypatch.setattr(backend, "referee_submit", lambda payload, who: sent.append(payload) or {"submission_id": "sub_1"})

    def look(*a, **k):
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(backtest, "memory_limit", look)
    tools, _ = build_tools(Session(backend=backend, cluster=fake_cluster()))
    tool = next(t for t in tools if t.__name__ == "propose_change")
    said = [asyncio.run(tool("shop", "checkout", "memory_usage", "down", 15, "killed", container="app", memory_limit="320Mi"))
            for _ in range(times)]
    return sent, said


SMALL = {"verdict": "too_small", "sentence": "Use at least 384Mi."}


def test_a_size_that_is_too_small_is_not_proposed_until_it_is_asked_for_again(backend, monkeypatch):  # noqa: F811
    sent, said = propose(backend, monkeypatch, SMALL)
    assert sent == [] and "at least 384Mi" in said[0]
    sent, said = propose(backend, monkeypatch, SMALL, times=2)
    assert len(sent) == 1 and "sub_1" in said[1] and "at least 384Mi" in said[1]


@pytest.mark.parametrize("found", [{"verdict": "unknown", "sentence": "x"}, ValueError("no Prometheus")])
def test_no_objection_or_no_history_holds_nothing_up(backend, monkeypatch, found):  # noqa: F811
    sent, said = propose(backend, monkeypatch, found)
    assert len(sent) == 1 and "sub_1" in said[0]


# ── the verdict ──────────────────────────────────────────────────────────────

LIMIT = {"kind": "patch_container", "container_patch": {"container": "app", "resources": {"limits": {"memory": "320Mi"}}}}
CACHE = {"kind": "patch_container", "container_patch": {"container": "app", "env": {"CACHE_MB": "100"}}}
ON_MEMORY = [{"metric": "memory_usage"}]


@pytest.mark.parametrize("action,words", [(LIMIT, "weak proof"), (CACHE, "proven")])
def test_a_number_the_change_moves_by_itself_is_weak_proof(action, words):
    from sniffdog.guard_context import outcome_words

    assert outcome_words("confirmed", {"actions": [action], "expectations": ON_MEMORY}) == words


def view_of(action):
    from backend.harness.contract import Evidence
    from backend.harness.referee import verdict_view

    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    row, attempt = ref._row(s["submission_id"]), ref.harness.memory.get_attempt(s["contract_id"])
    assert attempt.evidence is Evidence.CAUSAL
    raw = attempt.contract.model_dump(mode="json")
    raw["actions"] = [{**raw["actions"][0], **action}]
    attempt.contract = type(attempt.contract).model_validate(raw)
    return verdict_view(row, attempt)


def test_the_warning_comes_first_and_it_can_still_be_shipped():
    from sniffdog.ui import verdict_card

    from .test_chat_ui import ui_and_console

    view = view_of(LIMIT)
    assert view["words"] == "weak proof" and view["sentence"].startswith("Weak proof: memory use fell")
    assert "watch whether the trouble returns" in view["sentence"] and view["outcome"] == "confirmed"
    _, con = ui_and_console()
    con.print(verdict_card(view))
    assert "referee promote" in con.export_text()
    assert view_of(CACHE)["sentence"].startswith("Proven: memory use fell")


# ── tune ─────────────────────────────────────────────────────────────────────

def test_tune_never_calls_the_size_it_died_at_safe():
    from backend.harness import tune as T

    def plan(floor):
        settings = T.parse_settings(None, "256Mi,384Mi,512Mi", None)
        arms = [T.Arm(s.value, s.value, s.value, setting=s, state=T.SAFE) for s in settings]
        return T.Plan("shop", "checkout", "app", "t1", settings, "smallest", "", ["error_rate"], "256Mi", "", 2, arms=arms,
                      floor_mi=floor)

    def choose(floor):
        p = plan(floor)
        return T._decide_smallest(p, T.Config(), p.arms, "")

    assert "256Mi" in choose(None).sentence and "384Mi" in choose(384.0).sentence
    nothing = choose(1024.0)
    assert nothing.outcome == "none" and "1024Mi" in nothing.sentence


# ── after it shipped ─────────────────────────────────────────────────────────

def casualty(last, cause="OOMKilled"):
    c = C.Casualty(namespace="shop", workload="checkout", kind="Deployment", container="app")
    c.causes, c.memory_limit_mi, c.deaths = {cause: 1}, 320.0, 1
    c.first = c.last = last
    c.change = {"revision": 2, "minutes_before": 60.0, "words": ["memory limit 256Mi → 320Mi"]}
    return c


def shipped(at, metric="memory_usage"):
    journal.write("referee.shipped", "shipped: memory limit: 320Mi", ref="sub_1", namespace="shop", workload="checkout",
                  detail={"metric": metric}, at=at)


def test_a_kill_after_the_fix_says_the_fix_did_not_hold():
    from sniffdog.brief_cli import after_the_fix

    now = time.time()
    shipped(now - 7200)
    c = casualty(now - 60)
    after_the_fix(c)
    assert c.recurrence == "back 2.0 h after fix sub_1 shipped: it did not hold"
    command, _ = C.next_step(c, metrics=True)
    assert "rollout undo" not in command and "sniffdog tune shop/checkout" in command


@pytest.mark.parametrize("shipped_ago,metric,cause", [
    (30, "memory_usage", "OOMKilled"),  # the old pods may still have been stopping
    (-600, "memory_usage", "OOMKilled"),  # it died before the fix
    (7200, "p99_latency", "OOMKilled"),  # a fix for something else
    (7200, "memory_usage", "ImagePull"),
])
def test_what_the_fix_was_not_for_is_not_held_against_it(shipped_ago, metric, cause):
    from sniffdog.brief_cli import after_the_fix

    now = time.time()
    shipped(now - 60 - shipped_ago, metric)
    c = casualty(now - 60, cause)
    after_the_fix(c)
    assert c.recurrence == ""


def test_more_memory_is_never_rolled_back_after_a_memory_kill():
    c = casualty(time.time())
    c.still_dying = True
    assert "rollout undo" not in C.next_step(c, metrics=True)[0]
    c.change["words"].append("image app:1 → app:2")
    assert "rollout undo" in C.next_step(c, metrics=True)[0]


def test_the_journal_says_what_a_shipped_fix_was_for():
    from sniffdog.backends import LocalBackend

    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    LocalBackend._record_change(ref, s["submission_id"], run(ref.promote(s["submission_id"], approved_by="alice")))
    row, = [e for e in journal.read(0) if e["kind"] == "referee.shipped"]
    assert row["detail"]["metric"] == "memory_usage" and "320" not in json.dumps(row["detail"])
