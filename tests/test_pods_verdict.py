"""The verdict counts pods, not readings: what it calls proven, what it refuses to, and how it chooses how many copies."""

from __future__ import annotations

import asyncio
import math
import random

import httpx
import pytest

from backend.harness import Outcome
from backend.harness.causal import (
    CONFIRMED,
    CONTINUE,
    HARM,
    LESS_THAN_SAID,
    REFUTED,
    WITHIN_LUCK,
    CausalConfig,
    Judgement,
    add_pods,
    held_to_pods,
    judge_pods,
    less_than_said_words,
    new_pods,
    within_luck_words,
)
from backend.harness.contract import Action, ActionKind, Comparator, Expectation
from backend.harness.executors import K8sDeploymentExecutor
from backend.harness.prometheus import DEFAULT_QUERIES, PrometheusMetricSource, per_pod
from backend.harness.spread import (
    SMALLEST_SPREAD,
    Spread,
    copies_needed,
    early_alpha,
    learn,
    t_quantile,
    tilt,
)
from backend.harness.wording import copies_line

from .harness_helpers import contract
from .test_causal_canary import FakeApps, add, rig

CFG = CausalConfig()
DROP = Comparator.DROP_PCT


def run(coro):
    return asyncio.run(coro)


# ── the arithmetic ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("p,df,table", [(0.975, 1, 12.706), (0.975, 4, 2.776), (0.975, 10, 2.228), (0.95, 5, 2.015),
                                        (0.995, 3, 5.841), (0.975, 1000, 1.962)])
def test_students_t_matches_the_printed_tables(p, df, table):
    assert t_quantile(p, df) == pytest.approx(table, abs=0.0015)
    assert t_quantile(1 - p, df) == pytest.approx(-table, abs=0.0015)


def test_a_busy_hour_is_not_a_difference_between_pods():
    assert learn([{"a": 100, "b": 100}, {"a": 300, "b": 300}]).cv == SMALLEST_SPREAD
    apart = learn([{"a": 90, "b": 110}, {"c": 270, "d": 330}])
    assert apart.cv == pytest.approx(0.1414, abs=1e-3) and apart.pods == 4
    assert learn([{"a": 100}]) is None and learn([{"a": 0, "b": 0}]) is None


def test_early_looks_must_clear_a_much_higher_bar():
    looks = [early_alpha(0.05, f) for f in (0.2, 0.4, 0.6, 0.8, 1.0)]
    assert looks == sorted(looks) and looks[0] < 1e-4 and 0.03 < looks[-1] < 0.05


def test_more_copies_where_pods_differ_more_and_never_more_than_the_service_can_spare():
    alike, apart = Spread(0.02, 6, 9), Spread(0.12, 6, 9)
    assert copies_needed(alike, 0.15, 6) == copies_needed(alike, 0.15, 1) == 2  # never one: it could not show a wrong belief
    assert copies_needed(apart, 0.40, 6) < copies_needed(apart, 0.20, 6) <= 5
    assert copies_needed(Spread(0.5, 6, 9), 0.05, 50) == 5
    for runs in (1, 2, 3):
        n = copies_needed(Spread(0.5, 6, 9), 0.05, runs)
        assert n == runs + 1 and n / (runs + 2 * n) <= 0.4  # the changed copies' share of the traffic
    assert copies_needed(None, 0.15, 3, metric="cpu_usage") > 1  # nothing known: one copy can't show how much pods differ


# ── the verdict ──────────────────────────────────────────────────────────────

def trial(r, spread, effect=0.0, copies=3, polls=20, grow=0.0, level=400.0, noise=0.02):
    """One test: each pod has a level of its own that no amount of watching averages away."""
    changed = [level * (1 - effect) * (1 + r.gauss(0, spread)) for _ in range(copies)]
    unchanged = [level * (1 + r.gauss(0, spread)) for _ in range(copies)]
    acc = new_pods()
    for i in range(polls):
        rise = 1 + grow * i / polls
        add_pods(acc, {f"t{k}": v * (1 + r.gauss(0, noise)) for k, v in enumerate(changed)},
                 {f"c{k}": v * rise * (1 + r.gauss(0, noise)) for k, v in enumerate(unchanged)})
        yield acc, i


def verdict_of(r, prior=None, value=15, metric="memory_usage", **kw):
    """Looked at after every batch, as the product does, with a last look at the end."""
    j = None
    for acc, i in trial(r, **kw):
        if i % 4 == 3:
            j = judge_pods(acc, DROP, value, CFG, metric=metric, prior=prior, batch_size=4, looks=5, final=i == 19)
            if j.decision != CONTINUE:
                return j
    return j


@pytest.mark.parametrize("spread,copies", [(0.08, 2), (0.08, 3), (0.24, 4)])
def test_a_change_that_does_nothing_is_almost_never_called_proven(spread, copies):
    r = random.Random(7)
    prior = Spread(spread, 6, 9)
    said = [verdict_of(r, prior, spread=spread, copies=copies).decision for _ in range(600)]
    assert said.count(CONFIRMED) <= 0.035 * len(said) and said.count(HARM) <= 0.035 * len(said)


def test_watching_two_different_pods_for_longer_proves_nothing():
    """The mistake this replaces: hundreds of readings from two pods are still two pods."""
    acc = new_pods()
    r = random.Random(1)
    for _ in range(400):
        add_pods(acc, {"t": 80 * (1 + r.gauss(0, 0.01))}, {"c": 100 * (1 + r.gauss(0, 0.01))})
    j = judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=Spread(0.12, 6, 9), batch_size=4, looks=100, final=True)
    assert j.decision == CONTINUE and j.reason == WITHIN_LUCK and j.effect == pytest.approx(0.2, abs=0.01) and j.lower < 0
    said = within_luck_words("memory_usage", j, {"running": 4})
    assert said.startswith("it looked 20% better") and "with 1 copy a side" in said and "5 copies a side" in said


def test_real_improvements_are_found():
    r = random.Random(3)
    found = [verdict_of(r, Spread(0.08, 6, 9), spread=0.08, effect=0.4).decision for _ in range(200)]
    assert found.count(CONFIRMED) >= 0.95 * len(found)
    assert verdict_of(r, Spread(0.08, 6, 9), spread=0.08, effect=-0.6).decision == HARM


@pytest.mark.parametrize("polls,said", [(25, CONFIRMED), (12, CONFIRMED), (7, CONFIRMED), (5, CONTINUE)])
def test_a_short_test_is_judged_on_its_pods_when_it_is_over(polls, said):
    """Two minutes of readings from pods that all agree used to end in "can't tell", for want of a third minute."""
    r, acc = random.Random(6), new_pods()
    for _ in range(polls):
        add_pods(acc, {f"t{k}": (38 + 3 * k) * (1 + r.gauss(0, 0.01)) for k in range(2)}, {f"c{k}": (81 + 3 * k) * (1 + r.gauss(0, 0.01)) for k in range(2)})
    prior = Spread(0.042, 3, 4)
    during = judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=prior, batch_size=12, looks=3)
    assert during.decision == CONTINUE and "long enough" in during.reason  # while it runs there is no hurry
    assert judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=prior, batch_size=12, looks=3, final=True).decision == said


def test_a_leak_that_stopped_shows_in_the_latest_level():
    r = random.Random(5)
    said = [verdict_of(r, Spread(0.05, 6, 9), spread=0.05, grow=0.9) for _ in range(60)]
    assert sum(j.decision == CONFIRMED for j in said) >= 55 and any(j.basis == "latest" for j in said)


def test_no_benefit_worth_the_claim_is_ruled_out():
    j = verdict_of(random.Random(2), Spread(0.02, 6, 9), spread=0.02, copies=3)
    assert j.decision == REFUTED and "15%" in j.reason


def test_a_copy_that_was_sent_less_traffic_does_not_look_thriftier():
    def judged(sent):
        acc = new_pods()
        for i in range(20):
            add_pods(acc, {f"t{k}": 60 + k + i % 2 for k in range(3)}, {f"c{k}": 100 + k + i % 2 for k in range(3)},
                     ({f"t{k}": sent + k for k in range(3)}, {f"c{k}": 100.0 + k for k in range(3)}))
        return judge_pods(acc, DROP, 15, CFG, metric="cpu_usage", prior=Spread(0.03, 6, 9), batch_size=4, looks=5, final=True)

    assert judged(100.0).decision == CONFIRMED and judged(100.0).traffic is None
    starved = judged(62.0)
    assert starved.decision != CONFIRMED and starved.traffic < -0.3
    assert tilt([62, 63], [100, 101], "error_rate") == 0.0  # a share of requests does not follow their number


def test_what_was_known_is_dropped_when_the_tests_own_pods_contradict_it():
    """The service's pods used to be alike, and the copies are not (other machines, a cold cache)."""
    r, wrong = random.Random(8), Spread(0.02, 6, 9)
    said = [verdict_of(r, wrong, spread=0.10, copies=3).decision for _ in range(400)]
    assert said.count(CONFIRMED) <= 0.04 * len(said)
    acc = new_pods()
    for _ in range(20):
        add_pods(acc, {"t0": 70, "t1": 100, "t2": 85}, {"c0": 100, "c1": 130, "c2": 115})
    j = judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=wrong, batch_size=4, looks=5, final=True)
    assert j.spread > 0.12 and j.decision != CONFIRMED


@pytest.mark.parametrize("late", [12, 24])
def test_copies_that_began_later_do_not_win_with_an_emptier_cache(late):
    """A new image takes a minute or two longer to arrive, and memory climbs with age."""
    def judged(older, effect=0.0):
        acc = new_pods()
        acc["older"] = older
        for i in range(60):
            fill = lambda age: 100 + 120 * (1 - math.exp(-age / 60))  # noqa: E731
            add_pods(acc, {f"t{k}": fill(i) * (1 - effect) * (1 + 0.01 * k) for k in range(3)},
                     {f"c{k}": fill(i + late) * (1 + 0.01 * k) for k in range(3)})
        return judge_pods(acc, DROP, 10, CFG, metric="memory_usage", prior=Spread(0.03, 6, 9), batch_size=12, looks=5, final=True)

    assert judged(0.0).effect > 0.05  # age alone looks like an improvement
    assert judged(-late).decision != CONFIRMED and judged(-late, effect=0.5).decision == CONFIRMED


def test_one_pod_a_side_has_to_clear_twice_the_bar():
    """Two single pods show nothing of how much pods differ, so what was known before is not taken at its word."""
    def judged(known, copies):
        acc = new_pods()
        for _ in range(20):
            add_pods(acc, {f"t{i}": 75.0 for i in range(copies)}, {f"c{i}": 100.0 for i in range(copies)})
        return judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=known, batch_size=4, looks=5, final=True)

    lone, pair, doubled = judged(Spread(0.05, 6, 9), 1), judged(Spread(0.05, 6, 9), 2), judged(Spread(0.10, 6, 9), 1)
    assert lone.spread == 0.10 and doubled.spread == 0.20 and pair.spread < 0.05
    assert lone.decision == CONTINUE and lone.reason == WITHIN_LUCK and pair.decision == CONFIRMED


def test_better_by_less_than_was_predicted_is_said_that_way():
    acc = new_pods()
    for _ in range(20):
        add_pods(acc, {"t0": 90, "t1": 91, "t2": 89}, {"c0": 100, "c1": 101, "c2": 99})
    e = Expectation(metric="memory_usage", comparator=DROP, value=15, within_seconds=300)
    j = judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=Spread(0.02, 6, 9), batch_size=4, looks=5, final=True)
    assert j.decision != CONFIRMED and j.lower > 0
    if j.decision == CONTINUE:
        assert j.reason == LESS_THAN_SAID
        assert less_than_said_words(e, j).startswith("it is better, but by less than was predicted: 10% (95% interval ")


@pytest.mark.parametrize("effect,copies,decision", [(0.25, 2, CONTINUE), (0.25, 5, CONFIRMED), (0.9, 1, CONFIRMED), (-0.25, 1, CONTINUE)])
def test_a_side_read_as_a_whole_has_to_beat_what_pods_of_a_typical_service_do(effect, copies, decision):
    j = Judgement(CONFIRMED if effect > 0 else HARM, 5, effect, effect - 0.02, effect + 0.02, 100 * (1 - effect), 100.0)
    out = held_to_pods(j, "memory_usage", 0.15, CFG, copies, copies)
    assert out.decision == decision and out.lower < effect - 0.02 and out.upper > effect + 0.02


def test_a_pod_seen_only_briefly_does_not_vote():
    acc = new_pods()
    for i in range(20):
        add_pods(acc, {"t0": 50, "t1": 51, **({"late": 500} if i > 17 else {})}, {"c0": 100, "c1": 101})
    j = judge_pods(acc, DROP, 15, CFG, metric="memory_usage", prior=Spread(0.03, 6, 9), batch_size=4, looks=5, final=True)
    assert j.pods == [2, 2] and j.decision == CONFIRMED


# ── reading each pod from Prometheus ─────────────────────────────────────────

def test_every_default_metric_of_a_workload_can_be_read_pod_by_pod():
    for name, template in DEFAULT_QUERIES.items():
        split = per_pod(template)
        if name == "available_replicas":
            assert split is None
            continue
        assert "sum(" not in split and "pod) (" in split, split
    assert "by (le, pod)" in per_pod(DEFAULT_QUERIES["p99_latency"])


def _prom(handler):
    return PrometheusMetricSource("http://prom.test", transport=httpx.MockTransport(handler))


def _rows(values, ts=None):
    import time

    return httpx.Response(200, json={"status": "success", "data": {"result": [
        {"metric": {"pod": p}, "value": [ts or time.time(), str(v)]} for p, v in values]}})


def test_a_pod_without_a_clear_reading_is_left_out():
    src = _prom(lambda _: _rows([("a", 5), ("b", "NaN"), ("c", 7), ("c", 8), ("d", "+Inf")]))
    assert run(src.read_pods("k8s/shop/web", "memory_usage")) == {"a": 5.0}
    assert run(_prom(lambda _: _rows([("a", 5)], ts=1.0)).read_pods("k8s/shop/web", "memory_usage")) == {}  # stale


def test_traffic_falls_back_to_bytes_when_requests_are_not_counted():
    src = _prom(lambda r: _rows([("a", 900)]) if "network_receive" in r.url.params["query"] else _rows([]))
    assert run(src.read_traffic("k8s/shop/web")) == {"a": 900.0}


def test_the_spread_is_learned_from_pods_released_together_and_only_guessed_from_running_ones():
    import time

    now, asked = time.time(), []
    born = {"a1": now - 9e4, "a2": now - 9e4 + 5, "b1": now - 5e4, "b2": now - 5e4 + 8, "alone": now - 2e4, "new": now - 30}
    level = {"a1": 90, "a2": 110, "b1": 180, "b2": 220, "alone": 9000, "new": 1}

    def handler(request):
        p = request.url.params
        if request.url.path.endswith("query_range"):
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"pod": k}, "values": [[now, str(v)]]} for k, v in released.items()]}})
        asked.append(p)
        return _rows([(k, v) for k, v in level.items() if k in alive])

    released, alive = born, set(level)
    found = run(_prom(handler).known_spread("k8s/shop/web", "memory_usage", warmup=60, window=300))
    assert found.cv == pytest.approx(0.1414, abs=1e-3) and found.pods == 4 and len(asked) == 2 and all("time" in p for p in asked)
    released, alive = {}, {"a1", "a2"}
    hint = run(_prom(handler).known_spread("k8s/shop/web", "memory_usage"))
    assert hint.cv == pytest.approx(0.1414, abs=1e-3) and hint.df <= 3
    alive = {"alone"}
    assert run(_prom(handler).known_spread("k8s/shop/web", "memory_usage")) is None


# ── from the approval to the verdict ─────────────────────────────────────────

def spread_rig(scenario, pod_spread, copies, runs=6):
    h, ex, mem, events = rig(scenario)
    h.metrics.pod_spread, h.metrics.pods_a_side = pod_spread, copies
    ex.seed("default", "checkout-api", replicas=runs)
    return h, ex, mem, events


def test_the_product_itself_chooses_the_copies_unless_told_a_number(monkeypatch):
    """The command line and the server build their settings here: a default of one copy kept the choice from being used."""
    from backend.harness.runtime import _causal_config

    monkeypatch.delenv("SNIFFDOG_CAUSAL_REPLICAS", raising=False)
    assert _causal_config().replicas == 0
    monkeypatch.setenv("SNIFFDOG_CAUSAL_REPLICAS", "2")
    assert _causal_config().replicas == 2


def test_what_was_approved_is_what_runs():
    h, ex, mem, events = spread_rig("real_fix", 0.10, 3)
    c = add(mem, contract(cid="fc_many", within=300))
    plan = run(h.plan_copies(c))
    assert plan["copies"] > 1 and plan["share"] <= 0.4 and plan["spread"]["memory_usage"]["cv"] == 0.10
    h.metrics.pod_spread = 0.001  # it changes its mind only before anyone was asked
    assert run(h.plan_copies(c)) == plan
    h.metrics.pod_spread = 0.05
    started = []
    make = ex.create_arms

    async def create(*a, **kw):
        started.append(kw)
        return await make(*a, **kw)

    ex.create_arms = create
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED and started[0]["replicas"] == plan["copies"]
    assert started[0]["lifetime"] > 300 + CFG.warmup_seconds  # the clean-up timer never ends a test that still runs
    detail = mem.get_attempt(c.id).detail
    assert detail["causal"]["memory_usage"]["pods"] == [3, 3] and detail["measured"]["metrics"][0]["polls"] > 0
    assert any(f"{plan['copies']} copies a side" in str(e) for e in events)


def test_an_effect_inside_the_pods_own_differences_is_neither_proven_nor_refuted():
    h, ex, mem, _ = spread_rig("real_fix", 0.45, 2, runs=1)
    c = add(mem, contract(cid="fc_luck", within=300))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.INCONCLUSIVE and "that could be chance" in report.detail, report.detail


def test_a_test_goes_on_when_not_every_copy_finds_room():
    h, ex, mem, events = spread_rig("real_fix", 0.05, 2)
    ready = ex.arms_ready

    async def one_is_missing(arms, *, every=True):
        return False if every else await ready(arms)

    ex.arms_ready = one_is_missing
    c = add(mem, contract(cid="fc_room", within=300))
    mem.annotate(c.id, "copies", {"copies": 3, "running": 6, "share": 0.25, "spread": {}})
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED
    assert any("not every copy could start" in str(e) for e in events)


def test_the_person_is_told_how_many_copies_and_how_much_traffic():
    assert copies_line(None) == "tested on a copy next to an unchanged copy, both taking live traffic"
    said = copies_line({"copies": 3, "running": 4, "share": 0.3, "spread": {"memory_usage": {"cv": 0.08}}})
    assert said.startswith("tested on 3 copies next to 3 unchanged ones") and "about 30% of it" in said and "8%" in said


# ── copies that outlive nobody ───────────────────────────────────────────────

class Refused(Exception):
    status = 403


class FakeBatch:
    def __init__(self, log, refuse=False):
        self.log, self.refuse, self.jobs = log, refuse, []

    def create_namespaced_job(self, ns, body):
        if self.refuse:
            raise Refused("jobs.batch is forbidden")
        self.log.append("timer up")
        self.jobs.append(body)
        return {"metadata": {"name": body["metadata"]["name"], "uid": "uid-1"}}

    def delete_namespaced_job(self, name, ns, propagation_policy=None):
        self.log.append("timer down")


class LoggedApps(FakeApps):
    def __init__(self, log, stuck=False):
        super().__init__()
        self.log, self.stuck = log, stuck

    def create_namespaced_deployment(self, ns, body, dry_run=None):
        super().create_namespaced_deployment(ns, body, dry_run)
        self.log.append("copy up")

    def delete_namespaced_deployment(self, name, ns, propagation_policy=None):
        if self.stuck and "-sdb" in name:
            raise RuntimeError("the server is not answering")
        super().delete_namespaced_deployment(name, ns, propagation_policy)
        self.log.append("copy down")


def _limit_fix(cid="fc_timer001"):
    c = contract(cid=cid, within=300)
    c.actions = [Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="checkout-api", namespace="shop",
                        params={"increase_pct": 50})]
    return c, {"0": {"replicas": 4, "memory_limits": {"app": "512Mi"}}}


def test_a_clock_in_the_cluster_owns_the_copies_and_goes_last():
    log = []
    apps, batch = LoggedApps(log), FakeBatch(log)
    ex = K8sDeploymentExecutor(apps, batch_v1=batch)
    c, snaps = _limit_fix()
    arms = run(ex.create_arms(c, snaps, "two_arm", replicas=3, lifetime=1500))
    (job,) = batch.jobs
    spec = job["spec"]
    assert spec["parallelism"] == 0 and spec["activeDeadlineSeconds"] == 1500 and spec["ttlSecondsAfterFinished"] == 0
    assert spec["template"]["spec"]["containers"][0]["image"] == "shop/checkout:1.4"  # nothing new is ever pulled
    for body in apps.created:
        (owner,) = body["metadata"]["ownerReferences"]
        assert owner["kind"] == "Job" and owner["uid"] == "uid-1" and owner["name"] == arms["timer"] == job["metadata"]["name"]
        assert body["spec"]["replicas"] == 3
        assert body["spec"]["template"]["spec"]["topologySpreadConstraints"][0]["whenUnsatisfiable"] == "ScheduleAnyway"
    run(ex.delete_arms(arms))
    assert log == ["timer up", "copy up", "copy up", "copy down", "copy down", "timer down"]


def test_without_the_right_to_make_jobs_the_test_runs_as_before():
    log = []
    apps = LoggedApps(log)
    ex = K8sDeploymentExecutor(apps, batch_v1=FakeBatch(log, refuse=True))
    c, snaps = _limit_fix("fc_timer002")
    arms = run(ex.create_arms(c, snaps, "two_arm", replicas=1, lifetime=1500))
    assert "timer" not in arms and all("ownerReferences" not in b["metadata"] for b in apps.created) and len(apps.created) == 2


def test_the_clock_stays_while_a_copy_could_not_be_removed():
    log = []
    ex = K8sDeploymentExecutor(LoggedApps(log, stuck=True), batch_v1=FakeBatch(log))
    c, snaps = _limit_fix("fc_timer003")
    arms = run(ex.create_arms(c, snaps, "two_arm", replicas=1, lifetime=1500))
    out = run(ex.delete_arms(arms))
    assert any(line.startswith("could not delete") for line in out) and "timer down" not in log


# ── tuning finds, a test proves ──────────────────────────────────────────────

def test_tuning_says_when_one_copy_a_setting_cannot_prove_the_lead():
    from backend.harness import tune as T

    def result(spread):
        settings = T.parse_settings("POOL=10,20", None, None)
        plan = T.Plan("shop", "web", "app", "t1", settings, "p99_latency", "down", [], "5", "", 3, spread=spread)
        plan.arms = [T.Arm("unchanged", "u", "u", ready=True, state="unchanged")] + [
            T.Arm(s.slug, s.slug, s.slug, setting=s, ready=True, state=state, judged={"p99_latency": {
                "effect": e, "lower": e - 0.05, "upper": e + 0.05, "treatment_level": 100 * (1 - e), "control_level": 100.0}})
            for s, e, state in zip(settings, (0.30, 0.02), (T.BETTER, T.NO_BETTER))]

        class Ran:
            unchanged = plan.arms[0]

        return T.decide(plan, T.Config(), Ran())

    sure, unsure = result({"cv": 0.02, "df": 6.0, "pods": 9, "known": True}), result({"cv": 0.25, "df": 6.0, "pods": 9, "known": True})
    assert sure.proven and sure.sentence.startswith("Winner: ") and not sure.prove
    assert unsure.outcome == "winner" and not unsure.proven and unsure.sentence.startswith("Looks best: ")
    assert "tested on its own" in unsure.prove


def test_tunings_copies_get_the_same_clock():
    from backend.harness import tune as T

    log = []
    apps, batch = LoggedApps(log), FakeBatch(log)
    settings = T.parse_settings(None, "256Mi,384Mi", None)
    plan = T.Plan("shop", "checkout-api", "app", "t9", settings, "memory_usage", "down", [], "512Mi", "", 4)
    tuner = T.Tuner(plan, apps, None, lambda *_: None, T.Config(seconds=600), batch=batch)
    tuner.create(apps.original)
    assert [b["metadata"]["ownerReferences"][0]["uid"] for b in apps.created] == ["uid-1"] * 3
    assert batch.jobs[0]["spec"]["activeDeadlineSeconds"] > 600 + 300 + 60
    tuner.cleanup()
    assert log[-1] == "timer down"


def test_a_clearly_worse_change_is_called_harm_not_just_not_proven():
    """The test stopped at "not proven" as soon as the claim was ruled out, a look before it could say "made it worse"."""
    r = random.Random(11)
    said = [verdict_of(r, Spread(0.05, 6, 9), spread=0.05, effect=-0.3, copies=3).decision for _ in range(300)]
    assert said.count(HARM) >= 0.85 * len(said) and said.count(REFUTED) <= 0.02 * len(said)


def test_two_claims_about_one_metric_are_refused_not_judged_by_the_last():
    """The verdict is kept per metric, so "fall 70%" next to "fall 15%" was proven by the 15% alone."""
    from backend.harness.contract import Expectation, FixContract

    c = contract(cid="fc_two")
    twice = [Expectation(metric="memory_usage", comparator=DROP, value=v, within_seconds=300) for v in (70, 15)]
    with pytest.raises(ValueError, match="same metric"):
        FixContract.model_validate({**c.model_dump(mode="json"), "expectations": [e.model_dump(mode="json") for e in twice]})


def test_the_share_of_traffic_is_right_for_a_restart_too():
    """A restart is tried as fresh copies next to the pods already running: those have no copies of their own."""
    from backend.harness.contract import Action, ActionKind

    for runs in (1, 2, 6):
        h, ex, mem, _ = spread_rig("real_fix", 0.3, 3, runs=runs)
        c = contract(cid=f"fc_re{runs}", within=300)
        c.actions = [Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout-api", namespace="default")]
        plan = run(h.plan_copies(add(mem, c)))
        assert plan["share"] == pytest.approx(plan["copies"] / (runs + plan["copies"]), abs=1e-3) and (plan["share"] <= 0.4 or plan["copies"] == 1)


# ── the ages of the copies ───────────────────────────────────────────────────

def pod(name, *started):
    return {"metadata": {"name": name}, "status": {"containerStatuses": [
        {"state": {"running": {"startedAt": at}}} if at else {"state": {"waiting": {"reason": "ContainerCreating"}}} for at in started]}}


def test_how_far_apart_the_copies_started_is_read_from_kubernetes():
    class Apps:
        def read_namespaced_deployment(self, name, ns):
            return {"spec": {"selector": {"matchLabels": {"arm": name}}}}

    class Core:
        pods = {"arm=t": [pod("t1", "2026-12-23T10:02:00Z", "2026-12-23T10:02:10Z"), pod("t2", "2026-12-23T10:02:30Z"), pod("t3", None)],
                "arm=c": [pod("c1", "2026-12-23T10:00:00+00:00"), pod("c2", "2026-12-23T10:00:20Z")]}

        def list_namespaced_pod(self, ns, label_selector=None):
            return {"items": self.pods[label_selector]}

    ex = K8sDeploymentExecutor(Apps(), Core())
    arms = {"namespace": "shop", "treatment": {"name": "t"}, "control": {"name": "c"}}
    # a pod is as old as its last program; one that has not started has no age
    assert asyncio.run(ex.started_apart(arms)) == pytest.approx(-(140 - 10))
    assert asyncio.run(ex.started_apart({**arms, "control": {"name": "c", "existing": True}})) == 0.0  # a restart: age is the point
    Core.pods["arm=c"] = []
    assert asyncio.run(ex.started_apart(arms)) == 0.0
    assert asyncio.run(K8sDeploymentExecutor(Apps()).started_apart(arms)) == 0.0


def test_the_age_gap_reaches_the_verdict_and_the_receipt():
    async def later(arms):
        return -60.0

    async def broken(arms):
        raise RuntimeError("may not list pods")

    for ask, polls in ((later, -12.0), (broken, 0.0)):
        h, ex, mem, _ = rig("real_fix", causal=CFG)
        ex.started_apart = ask
        c = add(mem, contract(cid="fc_ages0001", within=300, sustain=20))
        report = asyncio.run(h.execute(c.id, approved_by="alice"))
        assert report.outcome.value == "confirmed"
        measured = mem.get_attempt(c.id).detail["measured"]
        assert measured["metrics"][0]["older"] == pytest.approx(polls, abs=0.8) and measured["every"] == 5.0
        assert measured["lasted"] >= 5.0 * (measured["metrics"][0]["polls"] - 2)


def test_a_restart_is_described_as_what_it_is():
    said = copies_line({"copies": 2, "running": 4, "share": 0.33, "against": "running"})
    assert said.startswith("tested on 2 fresh copies next to the pods that run now, all taking live traffic; the changed ones get about 33%")
