"""The causal canary's statistics: error rates measured by simulation, not assumed."""

import random

from backend.harness.causal import (
    CONFIRMED,
    CONTINUE,
    FRESH_VS_AGED,
    HARM,
    REFUTED,
    TWO_ARM,
    CausalConfig,
    add_pair,
    arm_names,
    choose_design,
    confidence_radius,
    _line,
    judge,
    new_series,
    trend_radius,
)
from backend.harness.contract import Action, ActionKind, Comparator, Expectation, FixContract
from backend.harness.kinds import pod_names

CFG = CausalConfig()


def _run(treat_mean, ctrl_mean=100.0, *, comparator=Comparator.DROP_PCT, value=15.0, noise=5.0, batches=40,
         batch_size=4, ar=0.0, seed=0, cfg=CFG, ctrl_slope=0.0, treat_slope=0.0, walk=0.0, looks=None):
    """Judge after every batch (peeking at each look) and return the first decision.

    A slope grows an arm's mean by that much per observation: a leak the fix stops, or one both arms share.
    ``walk`` is the step of a random walk that wanders both arms together (a slow shared drift, not a trend).
    ``looks``, when given, collects the decision at every look."""
    rng = random.Random(seed)
    series = new_series()
    et = ec = wander = 0.0
    for i in range(batches * batch_size):
        et = ar * et + rng.gauss(0, noise)  # AR(1) when ar > 0
        ec = ar * ec + rng.gauss(0, noise)
        shared = rng.gauss(0, 10)  # load swings hit both arms: the reason for a control arm
        if walk:
            wander += rng.gauss(0, walk)
        add_pair(series, treat_mean + treat_slope * i + shared + wander + et,
                 ctrl_mean + ctrl_slope * i + shared + wander + ec, batch_size)
        if series["pending"] == 0:
            j = judge(series, comparator, value, cfg)
            if looks is not None:
                looks.append(j.decision)
            if j.decision != CONTINUE:
                return j
    return judge(series, comparator, value, cfg)


def test_no_effect_is_almost_never_confirmed_even_when_peeking_every_batch():
    trials = 400
    false = sum(_run(100.0, seed=s, value=0.0).decision == CONFIRMED for s in range(trials))
    assert false / trials <= CFG.alpha, false


def test_autocorrelated_noise_stays_within_the_error_budget():
    """Polled, rate()-smoothed metrics are autocorrelated; an i.i.d. test would be overconfident (13-23%
    false confirmations at phi 0.6-0.8 before the long-run variance correction)."""
    for ar, batch in ((0.6, 4), (0.8, 4), (0.9, 12)):
        trials = 300
        false = sum(_run(100.0, seed=s, value=0.0, ar=ar, batch_size=batch).decision == CONFIRMED
                    for s in range(trials))
        assert false / trials <= CFG.alpha, (ar, false)


def test_a_real_effect_is_confirmed():
    hits = [_run(78.0, seed=s) for s in range(50)]  # 22% better than control, 15% predicted
    assert sum(j.decision == CONFIRMED for j in hits) >= 45
    assert all(0.10 < j.effect < 0.35 for j in hits if j.decision == CONFIRMED)


def test_a_leak_the_fix_stops_is_confirmed():
    """The control leaks, the treatment stays flat: the gap grows steadily, so the benefit is read on the line
    through the gap, at the latest look (the mean gap over the window is below the prediction early on).
    Unchanged from when it was an open case: at least 45 of 50 confirmed, with an effect of at least 0.15."""
    hits = [_run(100.0, ctrl_slope=0.8, ar=0.6, seed=s) for s in range(50)]  # control leaks, treatment flat
    assert sum(j.decision == CONFIRMED for j in hits) >= 45
    assert all(j.effect >= 0.15 for j in hits if j.decision == CONFIRMED)
    assert all(j.lower > 0 for j in hits if j.decision == CONFIRMED)  # what is shown agrees with the verdict


def test_a_stopped_leak_is_never_refuted_while_the_gap_is_still_building():
    """The gap is small in the first looks, and a test of its mean refuted the fix there."""
    for ar in (0.0, 0.6, 0.9):
        for seed in range(100):
            looks: list[str] = []
            _run(100.0, ctrl_slope=0.8, ar=ar, seed=seed, looks=looks)
            assert REFUTED not in looks, (ar, seed, looks)
            assert looks[:2] == [CONTINUE, CONTINUE], (ar, seed, looks)  # nothing is decided in the first looks


def test_a_slower_leak_is_confirmed_given_the_time_to_show_it():
    hits = [_run(100.0, ctrl_slope=0.2, ar=0.6, seed=s, batches=60) for s in range(50)]
    assert sum(j.decision == CONFIRMED for j in hits) >= 45


def test_a_fix_that_makes_a_leak_worse_is_harm_not_confirmed():
    out = [_run(100.0, ctrl_slope=0.8, treat_slope=1.6, ar=0.6, seed=s) for s in range(50)]
    assert sum(j.decision == HARM for j in out) >= 45
    assert CONFIRMED not in [j.decision for j in out]
    assert all(j.effect < 0 and j.upper < 0 for j in out if j.decision == HARM)


def test_a_leak_on_both_arms_is_not_an_effect():
    """The same leak on both arms leaves the gap with neither a level nor a trend. 300 seeds, peeking at every
    look, and the error budget is 5% in total (the mean test and the growth test split it, see ``judge``)."""
    trials = 300
    for ar in (0.8, 0.9):
        false = sum(_run(100.0, ctrl_slope=0.8, treat_slope=0.8, ar=ar, seed=s, value=0.0).decision == CONFIRMED
                    for s in range(trials))
        assert false / trials <= CFG.alpha, (ar, false)


def test_a_slow_wander_shared_by_both_arms_is_not_an_effect():
    trials = 300
    for walk in (1.0, 3.0):
        for ar in (0.0, 0.8):
            false = sum(_run(100.0, walk=walk, ar=ar, seed=s, value=0.0).decision == CONFIRMED
                        for s in range(trials))
            assert false / trials <= CFG.alpha, (walk, ar, false)


def test_strongly_autocorrelated_noise_in_small_batches_stays_within_the_error_budget():
    trials = 300
    false = sum(_run(100.0, seed=s, value=0.0, ar=0.9, batch_size=4).decision == CONFIRMED for s in range(trials))
    assert false / trials <= CFG.alpha, false


def test_the_growth_test_alone_stays_within_its_share_of_the_budget():
    """The two tests spend alpha * (1 - share) and alpha * share. The growth test with the mean test switched off
    (its share is almost everything) is held to the whole budget, on the nulls where it could be fooled."""
    only_line = CausalConfig(trend_share=1 - 1e-9)
    trials = 300
    for ar, batch in ((0.6, 4), (0.9, 4), (0.9, 12)):
        false = sum(_run(100.0, ctrl_slope=0.8, treat_slope=0.8, seed=s, value=0.0, ar=ar, batch_size=batch,
                         cfg=only_line).decision == CONFIRMED for s in range(trials))
        assert false / trials <= CFG.alpha, (ar, batch, false)


def test_the_line_interval_covers_the_true_gap_at_every_look():
    """The time-uniform interval's own guarantee: over a whole run, at every n, with the true noise scale."""
    trials, alpha, bad = 300, 0.05, 0
    for seed in range(trials):
        rng = random.Random(seed)
        series = new_series()
        for i in range(120):
            add_pair(series, 3.0 - 0.2 * i + rng.gauss(0, 2.0), 0.0, 4)  # a gap that is a line: 3 - 0.2 i
            line = _line(series, CFG)
            if line is None:
                continue
            u1 = (line["n"] - 1) / line["horizon"]
            r = trend_radius(line["n"], line["horizon"], 2.0, alpha, 1.0, u1)
            if abs(line["gap"] - (3.0 - 0.2 * i)) > r:
                bad += 1
                break
    assert bad / trials <= alpha, bad


def test_the_line_interval_narrows_with_data_and_widens_for_a_smaller_alpha():
    r = [trend_radius(n, 40.0, 1.0, 0.05, 1.0, (n - 1) / 40.0) for n in (8, 20, 80, 320)]
    assert r == sorted(r, reverse=True)
    assert trend_radius(20, 40.0, 1.0, 0.01, 1.0, 19 / 40.0) > trend_radius(20, 40.0, 1.0, 0.05, 1.0, 19 / 40.0)


def test_a_series_saved_before_the_growth_test_is_still_judged():
    """Older checkpoints hold none of the line's sums: they are judged by the mean test alone, as they were."""
    rng = random.Random(3)
    series = new_series()
    for _ in range(40):
        add_pair(series, 78.0 + rng.gauss(0, 5), 100.0 + rng.gauss(0, 5), 4)
    old = {k: v for k, v in series.items() if k not in ("cov_t", "cov_c")}
    assert judge(old, Comparator.DROP_PCT, 15.0, CFG).decision == CONFIRMED
    for _ in range(40):  # and it keeps being extended without the line, never with a wrong one
        add_pair(old, 78.0 + rng.gauss(0, 5), 100.0 + rng.gauss(0, 5), 4)
    assert "cov_t" not in old
    j = judge(old, Comparator.DROP_PCT, 15.0, CFG)
    assert j.decision == CONFIRMED and j.basis == "mean"
    assert "basis" in j.to_dict()


def test_a_smaller_effect_than_predicted_is_refuted_not_confirmed():
    out = [_run(96.0, seed=s, batches=120).decision for s in range(30)]  # 4% real, 15% predicted
    assert CONFIRMED not in out
    assert out.count(REFUTED) >= 25


def test_a_fix_that_hurts_is_flagged_as_harm():
    assert _run(140.0, seed=1).decision == HARM


def test_shared_load_swings_cancel_out():
    """A huge swing that hits both arms (traffic drop) must not look like an effect."""
    series = new_series()
    for i in range(40):
        load = 100.0 if i < 20 else 40.0  # traffic collapses mid-observation
        add_pair(series, load + (i % 3), load + ((i + 1) % 3), 4)
    assert judge(series, Comparator.DROP_PCT, 15.0, CFG).decision != CONFIRMED


def test_absolute_predictions_also_need_the_level():
    # treatment clearly better than control but still above the predicted ceiling of 50
    j = _run(80.0, comparator=Comparator.LT, value=50.0, seed=3)
    assert j.decision != CONFIRMED


def test_confidence_radius_shrinks_and_is_wider_for_smaller_alpha():
    r = [confidence_radius(n, 1.0, 0.05, 10.0) for n in (2, 10, 100, 1000)]
    assert r == sorted(r, reverse=True)
    assert confidence_radius(10, 1.0, 0.01, 10.0) > confidence_radius(10, 1.0, 0.05, 10.0)


def _contract(*kinds, target="checkout-api"):
    acts = []
    for k in kinds:
        params = {"delta": 1} if k is ActionKind.SCALE_DEPLOYMENT else (
            {"increase_pct": 25} if k is ActionKind.PATCH_MEMORY_LIMIT else {})
        acts.append(Action(kind=k, target=target, namespace="shop", params=params))
    return FixContract(id="fc_abcdef123456", hypothesis="hyp", actions=acts,
                       expectations=[Expectation(metric="memory_usage", comparator="drop_pct", value=15,
                                                 within_seconds=300)])


def test_design_choice():
    assert choose_design(_contract(ActionKind.RESTART_DEPLOYMENT)) == FRESH_VS_AGED
    assert choose_design(_contract(ActionKind.PATCH_MEMORY_LIMIT)) == TWO_ARM
    assert choose_design(_contract(ActionKind.PATCH_MEMORY_LIMIT, ActionKind.RESTART_DEPLOYMENT)) == TWO_ARM
    assert choose_design(_contract(ActionKind.SCALE_DEPLOYMENT)) is None  # changes everyone's load
    assert choose_design(_contract(ActionKind.NOTIFY)) is None


def test_arm_names_never_match_the_original_pod_pattern():
    import re

    names = arm_names(_contract(ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api"))
    assert names == {"treatment": "checkout-api-sdtabcdef", "baseline": "checkout-api-sdbabcdef"}
    original_pods = re.compile(pod_names("checkout-api"))  # what the PromQL templates select
    assert original_pods.fullmatch("checkout-api-7d9f8b6c5d-x2k4q")
    for arm in names.values():
        assert not original_pods.fullmatch(f"{arm}-7d9f8b6c5d-x2k4q") and re.fullmatch(pod_names(arm), f"{arm}-7d9f8b6c5d-x2k4q")
    long = arm_names(_contract(ActionKind.RESTART_DEPLOYMENT, target="a" * 70))
    assert all(len(n) <= 63 for n in long.values())


def _until_deadline(treat_mean, *, batches=5, batch_size=12, noise=4.0, value=15.0, seed=0, ctrl_slope=0.0):
    """Production pacing (5 s polls, 60 s batches, a 300 s window): judged at every look, then once at the deadline."""
    rng = random.Random(seed)
    series = new_series()
    for i in range(batches * batch_size):
        shared = rng.gauss(0, 10)
        add_pair(series, treat_mean + shared + rng.gauss(0, noise), 100.0 + ctrl_slope * i + shared + rng.gauss(0, noise),
                 batch_size)
        if series["pending"] == 0:
            j = judge(series, Comparator.DROP_PCT, value, CFG)
            if j.decision != CONTINUE:
                return j
    return judge(series, Comparator.DROP_PCT, value, CFG, final=True)


def test_a_fix_that_does_nothing_is_not_proven_by_its_deadline():
    """Seen in review: with the growth test, a no-effect fix ended "couldn't tell" at the deadline, so a wrong fix
    stopped counting against the agent that proposed it."""
    out = [_until_deadline(100.0, seed=s).decision for s in range(100)]
    assert out.count(REFUTED) >= 95 and CONFIRMED not in out


def test_a_fix_that_works_is_still_proven_and_never_refuted_at_the_deadline():
    out = [_until_deadline(80.0, seed=s).decision for s in range(100)]  # 20% better, 15% predicted
    assert out.count(CONFIRMED) >= 95 and REFUTED not in out
