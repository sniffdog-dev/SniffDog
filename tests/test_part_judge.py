"""The verdict on some of a workload's own pods: each pod against its own past, one or two changed pods, and a leader that moves.

How often a change that did nothing was called proven was measured on real pods: 98 releases of 35 services on two production
clusters, a claim of 15%, five minutes, 1,720 to 1,840 tests each. The pods as they were / with pods that differ by a third
for good / with a leader that does 2.5 times the work and moves when it is restarted:

    memory   1 of 3 pods: 0.7% / 0.9% / 1.4%    2 of 6: 0.3% / 0.6% / 0.4%    3 of 9: 0.6% / 0.3% / 0.2%
    CPU      1 of 3 pods: 0.4% / 0.4% / 1.2%    2 of 6: 0.2% / 0.2% / 0.3%    3 of 9: 0.3% / 0.3% / 0.2%

One changed pod against one other is never called proven. The tests here hold the rule to that with pods drawn at random."""

from __future__ import annotations

import random

import pytest

from backend.harness.causal import (CONFIRMED, CONTINUE, HARM, MOVED, NO_PAST, CausalConfig, add_pods, judge_pods, looks_better,
                                    new_pods)
from backend.harness.contract import Comparator
from backend.harness.spread import Spread, own_past, unknown

CFG = CausalConfig()
DROP = Comparator.DROP_PCT


def tried(r, changed=1, beside=2, effect=0.0, spread=0.05, share=None, after=None, polls=20, level=400.0, metric="memory_working_set",
          prior="learned", past=True):
    """One test on a workload whose pods do unequal work: ``share`` of it before the test, ``after`` once all have restarted."""
    names = [f"db-{i}" for i in range(changed + beside)]
    share, after = share or [1.0] * len(names), after or share or [1.0] * len(names)
    was = {n: level * s * (1 + r.gauss(0, spread)) for n, s in zip(names, share)}
    # a restarted pod reads less, whatever it runs; how much less is each pod's own affair
    now = {n: level * s * 0.6 * (1 + r.gauss(0, spread)) for n, s in zip(names, after)}
    acc = new_pods()
    ours, others = names[:changed], names[changed:]
    if past:
        acc["before"] = {"changed": {n: was[n] for n in ours}, "unchanged": {n: was[n] for n in others}}
    known = own_past(metric, Spread(spread, 6, 9)) if prior == "learned" else prior
    for i in range(polls):
        add_pods(acc, {n: now[n] * (1 - effect) * (1 + r.gauss(0, 0.02)) for n in ours},
                 {n: now[n] * (1 + r.gauss(0, 0.02)) for n in others})
        if i % 4 == 3:
            j = judge_pods(acc, DROP, 15, CFG, metric=metric, prior=known, batch_size=4, looks=5, final=i == polls - 1)
            if j.decision != CONTINUE:
                return j
    return j


@pytest.mark.parametrize("changed,beside", [(1, 2), (2, 2), (3, 3)])
@pytest.mark.parametrize("leader", [None, "stays", "moves"])
def test_a_change_that_does_nothing_is_almost_never_called_proven(changed, beside, leader):
    r = random.Random(5)
    said = []
    for _ in range(500):
        share = after = None
        if leader:
            share = [1.0] * (changed + beside)
            share[r.randrange(len(share))] = 2.5
            after = share if leader == "stays" else r.sample(share, len(share))
        said.append(tried(r, changed, beside, share=share, after=after).decision)
    assert said.count(CONFIRMED) <= 0.035 * len(said) and said.count(HARM) <= 0.035 * len(said)


def test_pods_that_differ_for_good_do_not_hide_an_improvement():
    r = random.Random(2)
    found = [tried(r, effect=0.6, share=[1.0, 2.5, 1.0]) for _ in range(200)]  # one of the others does most of the work
    assert sum(j.decision == CONFIRMED for j in found) >= 0.6 * len(found)
    # the price of being careful: a leader that improves by 60% is then level with the others. It is seen, and not proven
    found = [tried(r, effect=0.6, share=[2.5, 1.0, 1.0]) for _ in range(200)]
    assert all(j.effect > 0.3 for j in found) and sum(j.decision == CONFIRMED for j in found) <= 0.03 * len(found)
    assert sum(j.reason == MOVED for j in found) >= 0.9 * len(found)


def test_the_leader_that_lost_its_work_is_not_an_improvement():
    r = random.Random(3)
    j = tried(r, share=[2.5, 1.0, 1.0], after=[1.0, 1.0, 1.0], spread=0.01)  # its work went to a pod that is not looked at
    assert j.effect > 0.5 and abs(j.plain) < 0.1  # against its own past it looks wonderful
    assert j.decision == CONTINUE and j.reason == MOVED and not looks_better(j, 0.15)
    j = tried(r, share=[1.0, 1.0, 1.0], after=[2.5, 1.0, 1.0], spread=0.01)
    assert j.effect < -1 and j.decision == HARM  # it does more work, and that is no trick of the comparison


def test_one_pod_against_one_can_only_look_better():
    r = random.Random(4)
    said = [tried(r, 1, 1, effect=0.6) for _ in range(200)]
    assert not any(j.decision == CONFIRMED for j in said) and sum(looks_better(j, 0.15) for j in said) >= 0.9 * len(said)
    idle = [tried(r, 1, 1) for _ in range(200)]
    assert not any(j.decision == CONFIRMED for j in idle) and sum(looks_better(j, 0.15) for j in idle) <= 0.1 * len(idle)


def test_a_past_that_is_not_known_proves_nothing_and_is_said():
    r = random.Random(6)
    acc = new_pods()
    acc["before"] = {"changed": {"db-2": 0.0}, "unchanged": {"db-1": 0.0, "db-0": 0.0}}  # no errors before, and some now
    for i in range(20):
        add_pods(acc, {"db-2": 1.0 * (1 + r.gauss(0, 0.02))}, {"db-1": 5.0, "db-0": 5.1})
    j = judge_pods(acc, DROP, 15, CFG, metric="error_rate", prior=Spread(0.03, 12, 9), batch_size=4, looks=5, final=True)
    assert j.decision == CONTINUE and j.reason == NO_PAST and looks_better(j, 0.15)


def test_what_is_known_beforehand_is_half_the_workloads_own_and_half_any_service():
    typical = unknown("memory_working_set")
    assert own_past("memory_working_set", None) == typical
    calm, wild = own_past("memory_working_set", Spread(0.01, 50, 9)), own_past("memory_working_set", Spread(0.6, 50, 9))
    assert 0.01 < calm.cv < typical.cv < wild.cv < 0.6 and calm.df == wild.df == 2 * typical.df


def test_a_limit_is_judged_in_the_metrics_own_unit():
    """The readings are compared as shares of the past, but "at most 300 MiB" is about what the pods use."""
    def at(level):
        r, acc = random.Random(8), new_pods()
        acc["before"] = {"changed": {"db-2": 900.0}, "unchanged": {"db-1": 900.0, "db-0": 900.0}}
        for _ in range(20):
            add_pods(acc, {"db-2": level * (1 + r.gauss(0, 0.01))}, {"db-1": 890.0, "db-0": 905.0})
        return judge_pods(acc, Comparator.LE, 300, CFG, metric="memory_working_set", prior=Spread(0.03, 12, 9), batch_size=4, looks=5,
                          final=True)

    assert at(250).decision == CONFIRMED and at(250).treatment_level == pytest.approx(250, rel=0.02)
    assert at(350).decision != CONFIRMED
