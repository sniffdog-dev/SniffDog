"""Sniffdog takes as little attention as it can (sniffdog/attention.py)."""


import pytest

from sniffdog import attention, backends

SERIOUS = {"id": "p1", "severity": "critical", "confidence": 0.9, "namespace": "shop", "workload": "checkout",
           "failure_type": "oom"}


@pytest.fixture(autouse=True)
def _own_journal(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "HOME", tmp_path)
    for var in ("SNIFFDOG_PROACTIVE", "SNIFFDOG_AUTO_FIX"):
        monkeypatch.delenv(var, raising=False)


def test_proactive_work_starts_by_only_recording_what_it_would_do():
    from backend.harness import journal

    d = attention.decide(SERIOUS)
    assert not d.act and d.mode == "observe" and d.rule == "serious predictions"
    [row] = journal.read(0, kinds=("proactive.observed",))
    assert "would have investigated oom on shop/checkout" in row["words"]


def test_in_auto_a_matching_rule_starts_work_and_the_work_carries_its_mandate():
    attention.save_policy(attention.Policy(mode="auto"))
    d = attention.decide(SERIOUS)
    assert d.act and d.mandate()["rule"] == "serious predictions" and d.mandate()["policy_version"]
    assert not attention.decide({**SERIOUS, "severity": "low"}).act  # no rule of the team's covers it
    assert not attention.decide({**SERIOUS, "confidence": 0.3}).act


def test_the_old_switch_and_the_environment_still_choose_the_mode(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_AUTO_FIX", "true")
    assert attention.policy().mode == "auto"
    monkeypatch.setenv("SNIFFDOG_PROACTIVE", "off")
    assert attention.policy().mode == "off" and not attention.decide(SERIOUS).act


def test_a_team_rule_can_narrow_proactive_work():
    attention.save_policy(attention.Policy(mode="auto", rules=[
        attention.Rule("payments only", severity_at_least="medium", min_confidence=0.5, namespaces=["payments"])]))
    assert not attention.decide(SERIOUS).act
    assert attention.decide({**SERIOUS, "namespace": "payments", "severity": "medium"}).act


def test_the_same_incident_is_announced_once_unless_a_person_must_act():
    key = attention.prediction_key(SERIOUS)
    assert attention.worth_saying(key, now=1000)
    assert not attention.worth_saying(key, now=1000 + 60)
    assert attention.worth_saying(key, needs_person=True, now=1000 + 120)
    assert attention.worth_saying(key, now=1000 + 120 + attention.QUIET_S)


def test_needs_you_lists_what_waits_for_a_person_and_nothing_when_healthy():
    now = 10_000.0
    assert attention.needs_you(fixes=[], timers=[], inbox=[], now=now) == []
    needs = attention.needs_you(
        fixes=[{"id": "f1", "status": "awaiting_approval", "workload": "shop/checkout"}, {"id": "f2", "status": "confirmed"}],
        timers=[{"id": "ch1", "status": "armed", "deadline": now + 120}, {"id": "ch2", "status": "armed", "deadline": now + 3600}],
        inbox=[{"id": "m1"}, {"id": "m2", "read_at": "x"}], now=now)
    words = [n.what for n in needs]
    assert words[0].startswith("ch1 is undone in 2 min") and needs[0].urgent  # most urgent first
    assert any("fix f1" in w for w in words) and not any("f2" in w for w in words)
    assert any("1 message for you" in w for w in words)
    assert not any("ch2" in w for w in words)  # far from its deadline: not yet a person's business


def test_observed_work_asks_for_review_until_it_is_reviewed():
    attention.decide(SERIOUS)
    assert any("would have investigated" in n.what for n in attention.needs_you(fixes=[], timers=[], inbox=[]))
    attention.mark_reviewed()
    assert attention.needs_you(fixes=[], timers=[], inbox=[]) == []


def test_a_planned_fix_stops_asking_once_another_one_was_proven():
    """Seen in a real session: the cache was made smaller and shipped, and two planned alternatives still asked for approval."""
    planned = {"id": "f1", "status": "proposed", "workload": "shop/checkout", "updated_at": 100.0}
    proven = {"id": "f2", "status": "confirmed", "workload": "shop/checkout", "updated_at": 200.0}

    def asks(*fixes):
        return [n.ref for n in attention.needs_you(fixes=list(fixes), timers=[], inbox=[], now=300.0)]

    assert asks(planned, proven) == []
    assert asks(planned, {**proven, "workload": "shop/cart"}) == ["f1"]
    assert asks({**planned, "updated_at": 250.0}, proven) == ["f1"]  # planned after that fix: the trouble is back
    assert asks(planned, {**proven, "status": "refuted"}) == ["f1"]


def test_a_change_that_waits_on_some_pods_is_told_while_there_is_time():
    now, part = 1_000_000.0, {"id": "sub_1", "where": "StatefulSet shop/db", "pods": "db-4", "size": 1, "until": 1_002_400.0, "proven": True}
    need, = attention.needs_you(fixes=[], timers=[], inbox=[], parts=[part], now=now)
    assert need.what.startswith("db-4 of StatefulSet shop/db has a proven change until ") and need.what.endswith("then it goes back"), need
    assert "sniffdog referee promote sub_1" in need.action and not need.urgent
    part = {**part, "pods": "2 of the 7 pods", "size": 2, "until": now + 600, "proven": False}
    need, = attention.needs_you(fixes=[], timers=[], inbox=[], parts=[part], now=now)
    assert need.what.startswith("2 of the 7 pods of StatefulSet shop/db have a change that looks better until ") and need.urgent
