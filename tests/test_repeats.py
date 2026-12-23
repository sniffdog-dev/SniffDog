import asyncio

import pytest
from langchain_core.messages import AIMessage

from .test_agent import Policy, backend, fake_cluster  # noqa: F401  (backend is a fixture)


def ask(backend, spec, decide):  # noqa: F811
    from langgraph.checkpoint.memory import InMemorySaver

    from sniffdog.agent import Session, build_agent, turn

    said, ran, results = [], [], []
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        primary_spec=spec)
    asyncio.run(turn(agent, "t1", "why is checkout restarting?", approve=None, on_message=said.append,
                     on_tool=lambda name, args: ran.append(args), on_result=lambda name, text: results.append(text)))
    return said, ran, results


def logs(pod, n, words="It was killed for memory. Let me look once more."):
    return AIMessage(content=words, tool_calls=[{"name": "k8s_logs", "args": {"pod": pod, "namespace": "shop"},
                                                 "id": f"c{n}"}])


@pytest.mark.parametrize("words,ends_with", [("It was killed for memory.", "It was killed for memory."),
                                             ("", "ask about one part of it.")])
def test_a_local_model_that_repeats_one_call_is_made_to_answer(backend, words, ends_with):  # noqa: F811
    said, ran, results = ask(backend, "local:bloodhound", lambda messages: logs("checkout-1", len(messages), words))
    assert len(ran) == 3 and "already made this call" not in results[0] and "already made this call" in results[1]
    assert said[-1].endswith(ends_with)


def test_different_calls_are_not_repeats(backend):  # noqa: F811
    def decide(messages):
        n = sum(m.type == "tool" for m in messages)
        return logs(f"checkout-{n}", n) if n < 6 else AIMessage(content="done")

    said, ran, results = ask(backend, "local:bloodhound", decide)
    assert len(ran) == 6 and said[-1] == "done" and not any("already made this call" in r for r in results)


def test_a_new_question_starts_counting_again():
    from langchain_core.messages import HumanMessage

    from sniffdog.repeats import times_asked

    earlier = [HumanMessage("a"), logs("checkout-1", 1), logs("checkout-1", 2), HumanMessage("b"), logs("checkout-1", 3)]
    assert max(times_asked(earlier).values()) == 1


def test_a_hosted_model_is_left_alone(backend):  # noqa: F811
    def decide(messages):
        n = sum(m.type == "tool" for m in messages)
        return logs("checkout-1", n) if n < 5 else AIMessage(content="done")

    said, ran, results = ask(backend, "anthropic:claude-haiku-5-5", decide)
    assert len(ran) == 5 and not any("already made this call" in r for r in results)
