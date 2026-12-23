"""What a person and two real models ran into on a live shop: a right repair undone, a right fix called harmful by one
noisy reading, a "yes" taken for a no, and a shipped fix the history did not know."""

import asyncio
from types import SimpleNamespace as NS

import pytest

from backend.harness import causal, journal
from backend.harness.contract import AbortCondition, Comparator

from .harness_helpers import contract as make_contract
from .test_chat_ui import DESCRIPTION, ui_and_console
from .test_referee import live_referee, run
from .test_rollback import referee, submission

# ── what a fix is judged on ──────────────────────────────────────────────────

MEASURED = ["error_rate", "p99_latency", "restart_count", "health"]


@pytest.mark.parametrize("problems,metric", [(["service checkout selects no pods"], "health"), ([], "error_rate")])
def test_what_is_broken_in_kubernetes_is_judged_there(problems, metric):
    """A Service that reaches no pod has no traffic, so no errors either: its error rate cannot improve."""
    ref, _, _ = referee()
    claim, _ = ref._claim(submission(rollback=True), MEASURED, {}, NS(problems=problems))
    assert claim.metric == metric


def guarded(metric, pct):
    c = make_contract()
    c.abort_if = [AbortCondition(metric=metric, comparator=Comparator.RISE_PCT, value=pct)]
    return c


@pytest.mark.parametrize("metric,pct,changed,unchanged,stops", [
    ("p99_latency", 25, 140.5, 98.6, False),  # the reading that stopped a right fix
    ("p99_latency", 25, 200.0, 98.6, True),
    ("p99_latency", 25, 40.0, 5.0, True),  # small, and many times slower
    ("error_rate", 20, 37.1, 0.0, True),
    ("error_rate", 20, 0.1, 0.0, False),  # one request in a thousand
    ("restart_count", 50, 2.0, 1.0, True),
])
def test_a_small_wobble_is_not_harm(metric, pct, changed, unchanged, stops):
    assert causal.tripped(guarded(metric, pct).abort_if[0], changed, unchanged) is stops


def test_harm_has_to_outlast_the_window_it_is_read_over():
    def stopped_after(metric, control, *readings):
        """Seconds until the test is stopped, with a reading every 5 s; the last one goes on."""
        since = {}
        for i in range(60):
            value = readings[min(i, len(readings) - 1)]
            since, harm = causal.lasting_harm(guarded(metric, 20), since, {metric: value}, {metric: control}, i * 5.0)
            if harm:
                return i * 5
    one_slow_request = [250.0] * 24 + [99.0]  # it stays in the two-minute window
    assert stopped_after("p99_latency", 99.0, *one_slow_request) is None
    assert stopped_after("p99_latency", 99.0, 250.0) == 130
    assert stopped_after("p99_latency", 99.0, *[250.0] * 20, None, 250.0) == 235  # a gap is no evidence
    assert stopped_after("error_rate", 0.0, 37.0) == 10  # a clear jump in errors
    assert stopped_after("error_rate", 0.0, 2.0) == 130
    assert stopped_after("error_rate", 0.0, *[2.0] * 5, 37.0) == 35  # the jump has its own clock
    assert stopped_after("restart_count", 0.0, 2.0) == 0  # a restart is a fact


class Readings:
    """Healthy pods, a claim that holds, and error rates read one after the other."""

    def __init__(self, errors):
        self.errors = list(errors)

    async def read(self, entity, metric):
        if metric == "error_rate":
            return self.errors.pop(0) if len(self.errors) > 1 else self.errors[0]
        return 50.0


@pytest.mark.parametrize("errors,outcome", [
    ([0.0, 0.0, 30.0, 0.0], "confirmed"),  # one bad reading in production does not undo a right fix
    ([0.0, 0.0, 30.0, 30.0, 30.0], "aborted"),
])
def test_production_is_put_back_for_lasting_harm_only(errors, outcome):
    from backend.harness import FixHarness, FixMemory

    from .harness_helpers import FakeClock, RealishExecutor

    clock, mem, ex = FakeClock(), FixMemory(), RealishExecutor()
    c = guarded("error_rate", 20)
    c.expectations[0] = c.expectations[0].model_copy(update={"comparator": Comparator.LT, "value": 90, "sustain_seconds": 5})
    mem.add_proposed(c)
    h = FixHarness(mem, [], Readings(errors), ex, poll_interval=5.0, clock=clock.now, sleep=clock.sleep)
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome.value == outcome, report.detail


# ── the approval question ────────────────────────────────────────────────────

def answered(*answers, code=""):
    ui, console = ui_and_console()
    left = list(answers)

    async def ask(prompt):
        return left.pop(0)
    got = asyncio.run(ui.approve({"name": "ship_change", "description": DESCRIPTION}, ask, code=code))
    assert not left
    return got


@pytest.mark.parametrize("words", ["y", "Yes", "Yes, ship it.", "yes please", "yes go ahead!"])
def test_a_plain_yes_is_a_yes(words):
    assert answered(words) == {"type": "approve"}


@pytest.mark.parametrize("words", ["yes, but use 128", "ok", "sure", "ship it", "yes if the freeze is over"])
def test_a_yes_with_something_in_it_is_asked_again(words):
    assert answered(words, "y") == {"type": "approve"}
    assert answered(words, "n") == {"type": "reject", "message": words}
    assert answered(words, "") == {"type": "reject", "message": words}


def test_a_yes_in_words_still_needs_the_code_where_one_is_asked():
    assert answered("Yes, ship it.", "k7", code="k7") == {"type": "approve"}
    assert answered("Yes, ship it.", "y", code="k7")["type"] == "reject"


# ── the history ──────────────────────────────────────────────────────────────

def history():
    return [(e["kind"], e["namespace"], e["workload"], e["words"]) for e in journal.read(0)]


def test_a_shipped_fix_is_in_the_history():
    from sniffdog.backends import LocalBackend

    ref, _, s = live_referee("real_fix")
    sid = s["submission_id"]
    LocalBackend._record_change(ref, sid, run(ref.approve(sid, by="alice")))
    assert not [h for h in history() if h[0].startswith("referee.")]  # a test on copies changed nothing
    LocalBackend._record_change(ref, sid, run(ref.promote(sid, approved_by="alice")))
    (kind, ns, workload, words), = [h for h in history() if h[0].startswith("referee.")]
    assert (kind, ns, workload) == ("referee.shipped", "shop", "checkout")
    assert words.startswith("shipped: ") and "container app" in words


def test_the_history_never_holds_a_value():
    from backend.harness.wording import history_line

    patch = {"container": "app", "env": {"CACHE_MB": "128", "OLD": None}, "args": ["--token", "s3cr3tvalue99"]}
    line = history_line({"actions": [{"kind": "patch_container", "namespace": "shop", "target": "checkout", "container_patch": patch}]})
    assert "CACHE_MB=…" in line and "unset OLD" in line and "128" not in line and "s3cr3tvalue99" not in line


def test_a_repair_that_was_put_back_says_so():
    from sniffdog.ui import verdict_card

    view = {"submission_id": "sub_1", "words": "not proven", "outcome": "refuted", "sentence": "Not improved: x.",
            "production_touched": True, "promotion": "applied_as_test", "on_copy": False,
            "put_back": True}
    _, con = ui_and_console()
    con.print(verdict_card(view))
    out = con.export_text()
    assert "changed for the test, then put back" in out and "applied as test" not in out


# ── finding things ───────────────────────────────────────────────────────────

def reader():
    from sniffdog.cluster import ClusterReader

    def missing(name, ns):
        raise type("ApiException", (Exception,), {"status": 404, "reason": "Not Found"})()

    def item(name, ns): return NS(metadata=NS(name=name, namespace=ns))
    def namespace(name):
        if name != "shop":
            missing(name, "")
        return NS()
    everywhere = NS(items=[item("provisioner", "local-path-storage"), item("checkout", "shop"), item("payments", "shop"),
                           item("coredns", "kube-system")])
    return ClusterReader(core=NS(read_namespace=namespace), prometheus_url="", apps=NS(
        read_namespaced_deployment=missing, list_namespaced_deployment=lambda ns: NS(items=[]),
        list_deployment_for_all_namespaces=lambda **kw: everywhere))


def test_a_name_that_is_somewhere_else_is_pointed_at():
    from sniffdog.cluster import ToolProblem

    with pytest.raises(ToolProblem, match="no deployment checkout in default.*It is in: shop"):
        reader().describe("deployment", "checkout", "default")
    with pytest.raises(ToolProblem) as nowhere:
        reader().describe("deployment", "chekout", "default")
    assert "It is in" not in str(nowhere.value)
    with pytest.raises(ToolProblem, match="shop is a namespace"):  # what a small model asked for
        reader().describe("deployment", "shop", "default")


def test_an_empty_namespace_says_where_the_others_are():
    said = reader().get("deployments", "default")
    assert said == ("no deployments in default; there are some in: shop (checkout, payments), "
                    "local-path-storage (provisioner)")


def test_a_slow_local_model_is_waited_for():
    """On a machine without a GPU, reading the first question alone can take minutes."""
    from sniffdog.llm import build_model

    assert build_model("local:bloodhound").request_timeout == 600.0  # not an httpx.Timeout: newer clients refuse it


def test_a_symptom_in_words_is_not_a_workload():
    from sniffdog.alibi import suffering

    assert suffering("2 of 2 pods of Deployment shop/checkout run out of memory", "shop", "checkout") == ("shop", "checkout")
    assert suffering("shop/cart", "shop", "checkout") == ("shop", "cart")
    assert suffering("cart", "shop", "checkout") == ("shop", "cart") and suffering("", "a", "b") == ("a", "b")



# ── the same, through a submission ───────────────────────────────────────────

def test_a_route_repair_is_judged_on_health_and_a_leak_on_its_metric():
    """Health decides where it can. Where a copy would show nothing, a metric does, as before."""
    from .test_object_changes import cluster_with_objects

    class Seen:
        broken, dying, problems = [], [], ["1 of 2 pods is not ready"]

        def to_dict(self): return {"broken": [], "dying": [], "problems": self.problems}

    async def observable(entity): return MEASURED
    async def health(sub, seen): return Seen()

    def judged_on(**change):
        ref, agent, _ = referee(cluster_with_objects())
        ref.harness._observable, ref._health = observable, health
        r = run(ref.submit(submission(**change), agent))
        assert r["status"] == "awaiting_approval", r
        return ref.harness.memory.get_attempt(r["contract_id"]).contract.expectations[0].metric
    assert judged_on(service={"name": "checkout", "selector": {"app": "checkout"}}) == "health"
    ref, _, _ = referee()
    ref.harness.causal = object()  # copies are on
    contract = run(ref._pinned(submission(rollback=True), type("A", (), {"handle": "bits"})()))
    assert contract  # the rollback can go on a copy
    fix = make_contract()
    assert run(ref._health_cannot_tell(fix.model_copy(update={"actions": contract}), Seen()))


# ── a test in which nothing went wrong ───────────────────────────────────────

def judged(control, comparator=Comparator.DROP_PCT, final=True):
    from backend.harness.causal import CausalConfig, add_pair, judge, new_series

    cfg, series = CausalConfig(batch_seconds=20, warmup_seconds=10), new_series()
    for c in control:
        add_pair(series, 0.0, c, 4)
    return judge(series, comparator, 100, cfg, final=final)


def test_two_quiet_copies_refute_nothing():
    """Checkout only dies in a rush. No rush came, neither copy died: that says nothing about the fix."""
    for final in (False, True):
        j = judged([0.0] * 60, final=final)
        assert j.decision == "continue" and "showed none" in j.reason
    assert judged([1.0, 2.0] * 30).decision != "continue"  # it did die: judged as before


def test_the_answer_says_why_it_cannot_tell_and_what_to_judge_on():
    from backend.harness.causal import nothing_to_improve

    e = make_contract().expectations[0].model_copy(update={"metric": "restart_count"})
    said = nothing_to_improve(e, judged([0.0] * 60))
    assert "the unchanged copy" in said and "restart" in said and "memory_usage" in said
    assert nothing_to_improve(e, judged([1.0, 2.0] * 30)) is None


def test_a_quiet_test_ends_as_could_not_tell():
    from backend.harness import FixHarness, FixMemory

    from .harness_helpers import FakeClock, RealishExecutor

    class Quiet:
        async def read(self, entity, metric):
            return 0.0

    clock, mem = FakeClock(), FixMemory()
    c = make_contract(abort=False)
    c.expectations[0] = c.expectations[0].model_copy(update={"metric": "restart_count", "value": 100})
    mem.add_proposed(c)
    h = FixHarness(mem, [], Quiet(), RealishExecutor(), poll_interval=5.0, clock=clock.now, sleep=clock.sleep)
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome.value == "inconclusive" and "did not restart during the test either" in report.detail


def test_the_agent_is_told_which_measure_shows_a_memory_fix():
    from unittest.mock import MagicMock

    from sniffdog.agent import build_tools

    reads, changes = build_tools(MagicMock())
    told = " ".join(next(t for t in [*reads, *changes] if t.__name__ == "propose_change").__doc__.split())
    assert "for a container that runs out of memory, memory_usage" in told
