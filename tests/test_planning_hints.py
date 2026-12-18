"""An add-on can give planning hints: short sentences for the model, and fix classes not to propose, with the reason."""

import asyncio
import json

import httpx

from backend.harness import ModelProposer

from .harness_helpers import RealishExecutor, prediction
from .test_harness_loop import GOOD, Rig, _chat, _model

FIX = "oom:patch_memory_limit"
SENTENCE = "On checkout-api, raising the limit held 4 of 5 times."


def run(coro):
    return asyncio.run(coro)


class Advisor:
    def __init__(self, hints=(), suppressed=None):
        self.answer = (list(hints), dict(suppressed or {}))
        self.asked = []

    def planning_hints(self, signature, target):
        self.asked.append((signature.failure_type, target))
        return self.answer


class Broken:
    def planning_hints(self, signature, target):
        raise RuntimeError("add-on bug")


class Versioned(RealishExecutor):
    async def workload_version(self, namespace, name):
        return "abc123abc123"


def _rig(advisor=None, executor=None):
    """A harness whose model proposes FIX; returns it with the user message the model saw."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["user"] = json.loads(json.loads(request.content)["messages"][1]["content"])
        return httpx.Response(200, json=_chat(json.dumps(GOOD)))

    rig = Rig(proposers=[ModelProposer(_model(handler))], executor=executor)
    rig.harness.advisor = advisor
    return rig, seen


def test_without_an_advisor_nothing_changes():
    rig, seen = _rig()
    plan = run(rig.harness.plan(prediction()))
    assert [p.contract.fix_class for p in plan.proposals] == [FIX]
    assert "hints" not in seen["user"] and "hints" not in plan.to_dict()
    assert all(e["type"] != "hints" for e in rig.events)


def test_hints_reach_the_model_the_plan_and_the_events():
    rig, seen = _rig(Advisor([SENTENCE]))
    plan = run(rig.harness.plan(prediction()))
    assert seen["user"]["hints"] == [SENTENCE]
    assert plan.hints == [SENTENCE] and plan.to_dict()["hints"] == [SENTENCE]
    assert [e["metadata"]["hints"] for e in rig.events if e["type"] == "hints"] == [[SENTENCE]]


def test_the_advisor_is_told_the_incident_and_the_workload():
    advisor = Advisor()
    rig, _ = _rig(advisor, Versioned())
    run(rig.harness.plan(prediction()))
    assert advisor.asked == [("oom", {"namespace": "default", "deployment": "checkout-api", "version": "abc123abc123"})]


def test_the_advisor_can_hold_back_a_fix_with_its_reason():
    rig, _ = _rig(Advisor(suppressed={FIX: "refuted 3 times on this workload"}))
    plan = run(rig.harness.plan(prediction()))
    assert plan.proposals == []
    assert plan.suppressed == [{"fix_class": FIX, "reason": "refuted 3 times on this workload"}]


def test_a_broken_advisor_never_breaks_planning():
    for advisor in (Broken(), object()):
        rig, seen = _rig(advisor)
        plan = run(rig.harness.plan(prediction()))
        assert [p.contract.fix_class for p in plan.proposals] == [FIX]
        assert "hints" not in seen["user"]


def test_the_chat_agent_sees_hints_only_when_there_are_some():
    from types import SimpleNamespace

    from sniffdog.agent import build_tools

    async def call(fn, *args, **kw):
        return fn(*args, **kw)

    def plan_seen(plan):
        session = SimpleNamespace(call=call, notes=None, backend=SimpleNamespace(plan=lambda iid: plan))
        tool = next(t for t in build_tools(session)[0] if t.__name__ == "plan_fixes")
        return run(tool("p1"))

    assert SENTENCE in plan_seen({"hints": [SENTENCE]})
    assert "hints" not in plan_seen({})
