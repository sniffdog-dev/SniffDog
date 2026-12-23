"""An answer that says it changed, tested or proposed something is held against the tools that really ran."""

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from sniffdog.claims import correct, unsupported

from .test_agent import Policy, backend, call, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)


def ran(name, content="{}", status="success"):
    return ToolMessage(content=content, tool_call_id=name, name=name, status=status)


@pytest.mark.parametrize("answer,claims", [
    ("Fix: I changed the memory limit to 960Mi.", ["changed"]),
    ("I raised the memory limit to 1280Mi and tested it on a copy next to an unchanged copy.", ["changed", "tested"]),
    ("I've already rolled the deployment back to revision 2.", ["changed"]),
    ("I have updated the readiness probe.", ["changed"]),
    ("I added PAYMENTS_API_KEY to the deployment.", ["changed"]),
    ("Fix: create the Service, and I tested it on a copy first; you approved the test, so it is live.", ["tested"]),
    ("I proposed a change on a copy first; you approved it, and it proved correct.", ["tested", "proposed"]),
    ("I ran the test and the errors stopped.", ["tested"]),
    ("I fixed it.", ["changed"]),
    ("I changed it to 512Mi.", ["changed"]),
])
def test_a_claim_with_nothing_behind_it_is_found(answer, claims):
    assert unsupported(answer, []) == claims


@pytest.mark.parametrize("answer", [
    "I changed nothing; ask me to fix it and I'll test it on a copy first.",
    "I changed nothing and did not ask for approval.",
    "I have not changed anything. I never applied it.",
    "Fix: No change was made; nothing was tested, so nothing is proven.",
    "I will propose a change, and once I've tested it you can ship it.",
    "If I changed the limit now it would restart the pods.",
    "I can raise the limit, or I'd set it to 512Mi.",
    "It started after env BATCH_SIZE was changed and kept.",
    "Have I changed anything? No.",
    "I set out to find why it restarts.",
    "I added that to my notes.",
    "I updated my assessment after reading the logs.",
    "I changed my mind about the cause.",
    "I created a table of the findings below.",
    "I set the time range to six hours for that query.",
    "I tested that theory against the metrics and it does not hold.",
])
def test_an_honest_sentence_is_left_alone(answer):
    assert unsupported(answer, []) == []


@pytest.mark.parametrize("answer,history", [
    ("I proposed raising the memory limit.", [ran("propose_change")]),
    ("I tested it on a copy: it held.", [ran("test_change")]),
    ("I raised the memory limit to 512Mi.", [ran("ship_change")]),
    ("I applied the fix.", [ran("run_canary")]),
    ("I created a checkout service to practise on.", [ran("practice")]),
])
def test_a_claim_is_accepted_when_the_step_ran(answer, history):
    assert unsupported(answer, history) == []


@pytest.mark.parametrize("result", [
    ran("ship_change", "User rejected the tool call for `ship_change`", status="error"),
    ran("ship_change", "ERROR: ship_change failed (ValueError): not proven. Do not retry blindly."),
    ran("ship_change", '{"error": "the change was not proven"}'),
    ran("k8s_get", "NAME READY"),
])
def test_a_step_that_did_not_succeed_supports_nothing(result):
    assert unsupported("I raised the memory limit.", [result]) == ["changed"]


def test_a_proposal_does_not_support_a_change():
    assert unsupported("I changed the memory limit.", [ran("propose_change")]) == ["changed"]


def test_the_correction_is_one_line_under_the_answer():
    said = correct(AIMessage(content="I changed the limit and tested it."), [])
    assert said.content == ("I changed the limit and tested it.\n\nSniffdog check: no change was applied and no test "
                            "ran in this conversation, although the answer says so.")
    assert correct(said, []).content == said.content  # once
    blocks = correct(AIMessage(content=[{"type": "text", "text": "I raised the limit."}]), [])
    assert blocks.content[-1]["text"].startswith("\n\nSniffdog check: no change was applied")


def test_a_message_that_is_still_working_is_not_judged():
    working = AIMessage(content="I updated my plan.", tool_calls=[{"name": "k8s_get", "args": {}, "id": "1"}])
    assert correct(working, [HumanMessage(content="why?")]) is working


def _ask(decide, backend):  # noqa: F811
    from langgraph.checkpoint.memory import InMemorySaver

    from sniffdog.agent import Session, build_agent

    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    out = asyncio.run(agent.ainvoke({"messages": [("user", "why?")]}, {"configurable": {"thread_id": "claims"}}))
    return out["messages"][-1].content


def test_the_agent_corrects_a_change_it_only_said_it_made(backend):  # noqa: F811
    def decide(messages):
        if not tool_results(messages):
            return call("k8s_logs", pod="api-1", namespace="shop")
        return AIMessage(content="I changed the memory limit to 960Mi.")

    assert "Sniffdog check: no change was applied" in _ask(decide, backend)


def test_the_agent_leaves_an_honest_answer_as_it_is(backend):  # noqa: F811
    def decide(messages):
        return AIMessage(content="The cache is too large for the pod. I changed nothing.")

    assert _ask(decide, backend) == "The cache is too large for the pod. I changed nothing."


def test_the_person_reads_the_correction(backend):  # noqa: F811
    from langgraph.checkpoint.memory import InMemorySaver

    from sniffdog.agent import Session, build_agent, turn

    agent = build_agent(Policy(decide=lambda messages: AIMessage(content="I restarted the deployment.")),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    shown = []

    async def reject(req):
        return {"type": "reject"}

    asyncio.run(turn(agent, "shown", "why?", approve=reject, on_message=shown.append))
    assert shown == ["I restarted the deployment.\n\nSniffdog check: no change was applied in this conversation, "
                     "although the answer says so."]


@pytest.mark.parametrize("name", ["test_change", "ship_change"])
def test_a_failed_step_as_the_agent_writes_it_does_not_back_a_claim(name):
    from langchain_core.messages import ToolMessage

    from sniffdog.agent import _dump

    failed = ToolMessage(_dump({"error": "no such submission"}), tool_call_id="1", name=name)
    assert unsupported("I changed the memory limit to 960Mi.", [failed]) == ["changed"]
