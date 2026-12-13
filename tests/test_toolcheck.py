"""Tool calls Sniffdog can trust (sniffdog/toolcheck.py)."""

import asyncio
import itertools

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog import toolcheck
from sniffdog.agent import Session, build_agent, turn

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)

_ids = itertools.count()
SCHEMAS = {"k8s_get": {"type": "object", "properties": {"kind": {"type": "string"},
                                                        "namespace": {"type": "string", "default": "default"}},
                       "required": ["kind"]}}


@pytest.fixture(autouse=True)
def _own_record(monkeypatch, tmp_path):
    monkeypatch.setattr(toolcheck, "_path", lambda: tmp_path / "toolcheck.json")
    toolcheck._PENDING.clear()


@pytest.mark.parametrize("args, words", [
    ('{"kind": "pods"}{"kind": "deployments"}', "two tool calls"),
    ('{"kind": "pods"', "not valid JSON"),
    ({"kind": "pods<|im_end|>"}, "control token"),
    ({"kind": ":"}, "placeholder"),
    ({"namespace": "demo"}, "'kind' is a required property"),
    ({"kind": 5}, "is not of type 'string'"),
])
def test_a_broken_call_is_named(args, words):
    assert any(words in p for p in toolcheck.problems("k8s_get", args, SCHEMAS))


def test_a_good_call_passes_and_an_unknown_tool_is_left_to_the_agent():
    assert toolcheck.problems("k8s_get", {"kind": "pods", "namespace": "demo"}, SCHEMAS) == []
    assert toolcheck.problems("read_file", {"path": "/etc"}, SCHEMAS) == []


def call(tool, **args):
    return AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": f"c{next(_ids)}"}])


def test_a_broken_call_goes_back_to_the_model_before_it_runs(backend):  # noqa: F811
    asked, ran = [], []

    def decide(messages):
        last = messages[-1]
        if getattr(last, "type", "") == "tool":
            return AIMessage(content="checkout is OOMKilled.")
        if "could not run your last tool call" in str(last.content):
            asked.append(str(last.content))
            return call("k8s_get", kind="pods", namespace="demo")
        return call("k8s_get", namespace="demo")  # 'kind' is missing

    cluster = fake_cluster()
    real_get = cluster.get
    cluster.get = lambda *a, **k: (ran.append(a), real_get(*a, **k))[1]
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=cluster), InMemorySaver())
    said = []
    asyncio.run(turn(agent, "t1", "why is checkout down?", approve=None, on_message=said.append))
    assert "'kind' is a required property" in asked[0]
    assert ran == [("pods", "demo")]  # only the corrected call ran
    assert said[-1] == "checkout is OOMKilled."
    toolcheck.record("unknown", 0, 0, flush=True)
    row = toolcheck._load().get("unknown") or {}
    assert row.get("calls") == 2 and row.get("bad") == 1


def test_an_unreliable_fallback_is_tried_last(tmp_path):
    toolcheck.record("groq:flaky", 20, 9, flush=True)
    toolcheck.record("openai:steady", 20, 0, flush=True)
    order, notes = toolcheck.order([("groq:flaky", object()), ("openai:steady", object())])
    assert [s for s, _ in order] == ["openai:steady", "groq:flaky"]
    assert "groq:flaky gets 45% of its tool calls wrong" in notes[0]


class Scripted(Policy):
    def bind_tools(self, tools, **kw):
        return self


def good_model(messages):
    q = str(messages[1].content)
    if getattr(messages[-1], "type", "") == "tool":
        return AIMessage(content="It was OOMKilled at its 64Mi memory limit.")
    if "Thanks" in q:
        return AIMessage(content="Glad to help.")
    if "50 log lines" in q:
        return call("k8s_logs", pod="checkout-7d9f8-x2k4q", namespace="demo", tail=50, previous=True)
    return call("k8s_get", kind="pods", namespace="demo")


def test_the_probe_measures_a_model_with_sniffdogs_own_tools():
    report = toolcheck.probe(Scripted(decide=good_model), "scripted:good")
    assert (report["ok"], report["of"]) == (4, 4), report
    assert toolcheck.last_probe("scripted:good")["ok"] == 4
    assert toolcheck.reliability("scripted:good") == 1.0

    def eager(messages):  # calls a tool even when thanked, and fills logs arguments wrong
        if getattr(messages[-1], "type", "") == "tool":
            return AIMessage(content="It was OOMKilled.")
        if "50 log lines" in str(messages[1].content):
            return call("k8s_logs", pod="checkout", namespace="demo")
        return call("k8s_get", kind="pods", namespace="demo")

    bad = toolcheck.probe(Scripted(decide=eager), "scripted:eager")
    assert bad["ok"] == 2
    assert "stays quiet when it needs none" in toolcheck.summary(bad)


def test_doctor_reports_the_measurement(monkeypatch):
    from sniffdog import doctor, llm

    monkeypatch.setattr(llm, "effective_chain", lambda env, cfg: ["scripted:good"])
    toolcheck.probe(Scripted(decide=good_model), "scripted:good")
    check = doctor.check_tool_calls(deep=False)
    assert check.ok is True and "4 of 4 worked" in check.detail


def test_a_model_whose_every_tool_call_fails_is_not_ready_and_the_doctor_says_why(monkeypatch):
    """Seen on a clean machine: every call errored (the model refused a setting) and the doctor still said Ready."""
    from sniffdog import doctor, llm

    class Refuses(Scripted):
        def invoke(self, messages, **kw):
            raise ValueError('`thinking={"type": "disabled"}` is not supported for claude-sonnet-5-5')

    monkeypatch.setattr(llm, "effective_chain", lambda env, cfg: ["scripted:refuses"])
    toolcheck.probe(Refuses(decide=good_model), "scripted:refuses")
    check = doctor.check_tool_calls(deep=False)
    assert check.ok is False and "0 of 4 worked" in check.detail
    assert "/thinking" in check.fix and "sniffdog setup" in check.fix  # the setting the model refused, and where to change it


def test_a_failed_probe_is_checked_again_instead_of_shown_for_a_week(monkeypatch):
    """Seen in review: after changing /thinking as advised, the doctor still showed the old 0/4 for days."""
    from sniffdog import agent, doctor, llm

    class Refuses(Scripted):
        def invoke(self, messages, **kw):
            raise ValueError("thinking disabled is not supported")

    monkeypatch.setattr(llm, "effective_chain", lambda env, cfg: ["scripted:fixed"])
    toolcheck.probe(Refuses(decide=good_model), "scripted:fixed")  # saved: 0/4
    monkeypatch.setattr(agent, "make_model", lambda spec: Scripted(decide=good_model))  # the setting was changed
    check = doctor.check_tool_calls(deep=True)
    assert check.ok is True and "4 of 4 worked" in check.detail


def _counting(factor: float):
    """A model that reports `factor` times the input tokens its request really holds, counted the way Claude counts
    them: the messages and the definitions of the tools it was given (JSON is about 3.5 characters a token), and a
    few hundred tokens of the provider's own instructions for using tools."""
    import json

    tools = len(json.dumps(toolcheck.tool_schemas(toolcheck._probe_tools()), default=str))

    def decide(messages):
        reply = good_model(messages)
        real = (sum(len(str(m.content)) for m in messages) + tools) / 3.5 + 500
        n = int(real * factor)
        reply.usage_metadata = {"input_tokens": n, "output_tokens": 20, "total_tokens": n + 20}
        return reply
    return decide


def test_a_model_that_counts_its_tool_definitions_is_not_called_dishonest():
    """Seen on Claude Sonnet 5.5: the doctor said its token counts looked wrong, because the estimate left out the
    tool definitions that every request carries."""
    assert toolcheck.probe(Scripted(decide=_counting(1.1)), "scripted:counts")["usage_honest"] is True
    assert toolcheck.probe(Scripted(decide=_counting(8)), "scripted:inflates")["usage_honest"] is False
    assert toolcheck.probe(Scripted(decide=_counting(0.1)), "scripted:hides")["usage_honest"] is False
