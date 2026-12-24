"""One yes is enough: when a person says yes to a test, the next thing they see is the approval for it, whichever model answers."""

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog import followthrough as F
from sniffdog.agent import Session, build_agent, turn

from .test_agent import Policy, backend, call, fake_cluster  # noqa: F401  (backend is a fixture)


def proposed(sid="sub_1", status="awaiting_approval"):
    return ToolMessage(json.dumps({"submission_id": sid, "status": status}, indent=1), name="propose_change", tool_call_id="p")


def after_test(words, sid="sub_1"):
    return ToolMessage(json.dumps({"submission_id": sid, "verdict": {"words": words}}, indent=1), name="test_change", tool_call_id="t")


# what people wrote in the recorded conversations, and what they meant
@pytest.mark.parametrize("said", ["Yes, test that on a copy first.", "yes", "test it", "ok test the fix", "go ahead",
                                  "sure, do it", "please test it on a copy", "Yep, try it"])
def test_a_yes_to_a_waiting_test_is_followed(said):
    assert F.owed([HumanMessage("why is it down?"), proposed(), AIMessage("Shall I?"), HumanMessage(said)]) == ("test_change", "sub_1")


@pytest.mark.parametrize("said", ["what would it change?", "no", "don't test it", "not yet, wait for the sale to end", "is it safe to test it?",
                                  "why 512?", "yes, but use 384Mi instead", "test it tomorrow"])
def test_anything_else_is_not(said):
    assert F.owed([HumanMessage("why?"), proposed(), HumanMessage(said)]) is None


def test_shipping_needs_a_word_about_shipping():
    talk = [HumanMessage("why?"), proposed(), HumanMessage("test it"), after_test("proven")]
    assert F.owed([*talk, HumanMessage("ship it")]) == ("ship_change", "sub_1")
    assert F.owed([*talk, HumanMessage("Yes, ship it.")]) == ("ship_change", "sub_1")
    for said in ("yes", "ok", "go ahead", "looks good", "should I ship it?", "don't ship it"):
        assert F.owed([*talk, HumanMessage(said)]) is None, said


@pytest.mark.parametrize("words", ["not proven", "made things worse", "couldn't tell", "blocked"])
def test_what_was_not_proven_is_never_pushed_towards_shipping(words):
    assert F.owed([HumanMessage("x"), proposed(), HumanMessage("test it"), after_test(words), HumanMessage("ship it")]) is None


def test_an_improvement_on_some_of_its_pods_waits_for_the_others():
    def tried(on_part):
        return ToolMessage(json.dumps({"submission_id": "sub_1", "verdict": {"words": "improved", "on_part": on_part}}, indent=1),
                           name="test_change", tool_call_id="t")

    talk = [HumanMessage("why?"), proposed(), HumanMessage("test it")]
    assert F.owed([*talk, tried(True), HumanMessage("ship it")]) == ("ship_change", "sub_1")
    assert F.owed([*talk, tried(False), HumanMessage("ship it")]) is None  # all of it has the change already


def test_nothing_is_owed_when_nothing_waits():
    assert F.owed([HumanMessage("yes, test it")]) is None
    assert F.owed([HumanMessage("x"), proposed(status="blocked"), HumanMessage("test it")]) is None
    assert F.owed([HumanMessage("test it"), proposed(), after_test("not proven")]) is None  # it did run, in this very answer
    declined = ToolMessage("not approved", name="test_change", tool_call_id="t", status="error")
    assert F.owed([HumanMessage("test it"), proposed(), declined]) is None  # a no at the approval is a no


def test_another_fix_is_not_the_one_that_waits_until_it_is_proposed():
    other = HumanMessage("OK, test the other fix you suggested.")
    assert F.owed([HumanMessage("x"), proposed("sub_1"), other]) is None
    assert F.owed([HumanMessage("x"), proposed("sub_1"), other, proposed("sub_2")]) == ("test_change", "sub_2")


def test_what_memory_put_under_the_words_does_not_count_as_the_person_speaking():
    from sniffdog import feed

    asked = HumanMessage(feed.beside("what is the pool size?", ["Always test it on a copy first"]))
    assert F.owed([HumanMessage("x"), proposed(), asked]) is None
    agreed = HumanMessage(feed.beside("yes, test it", ["checkout: never restart it before the sale. Why? It is slow."]))
    assert F.owed([HumanMessage("x"), proposed(), agreed]) == ("test_change", "sub_1")


def test_the_last_proposal_is_the_one_that_is_meant():
    assert F.owed([HumanMessage("x"), proposed("sub_1"), after_test("not proven"), proposed("sub_2"), HumanMessage("test it")]) == (
        "test_change", "sub_2")


def talk(backend, monkeypatch, decide, replies, answer="approve"):  # noqa: F811
    """A conversation as a person has it: {"asked": approvals shown, "said": what was answered, "ran": tests started}."""
    monkeypatch.setattr(backend, "ensure_agent", lambda who: None)
    monkeypatch.setattr(backend, "referee_submit", lambda payload, who: {"submission_id": "sub_1", "status": "awaiting_approval"})
    monkeypatch.setattr(backend, "referee_view", lambda sid: {"tested_on_copy": True, "submission_id": sid}, raising=False)
    monkeypatch.setattr(backend, "referee_reject", lambda sid, why: None, raising=False)
    got = {"asked": [], "said": [], "ran": []}
    monkeypatch.setattr(backend, "referee_approve", lambda sid, **kw: got["ran"].append(sid) or {
        "submission_id": sid, "verdict": {"words": "proven"}})

    async def approve(req):
        got["asked"].append(req["name"])
        return {"type": answer, **({"message": "not now"} if answer == "reject" else {})}

    async def go():
        agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                            primary_spec="anthropic:claude-haiku-5-5")
        for text in replies:
            await turn(agent, "t1", text, approve=approve, on_message=got["said"].append)
    asyncio.run(go())
    return got


def hesitant(messages):
    """The default model as it was recorded: it proposes, and then asks in words for the approval that only the test shows."""
    said = [str(m.content) for m in messages if m.type == "human"]
    ran = [m.name for m in messages if m.type == "tool"]
    if "Call test_change" in said[-1] and "test_change" not in ran:
        return call("test_change", submission_id="sub_1")
    if any("test" in s.lower() for s in said) and "propose_change" not in ran:
        return call("propose_change", namespace="shop", deployment="checkout", metric="error_rate", direction="down", min_effect_pct=15,
                    why="errors", container="app", env={"POOL": "20"})
    if "test_change" in ran:
        return AIMessage("It was tested.")
    return AIMessage("I can't start the copy test myself, because it needs your approval first." if "propose_change" in ran else "The pool is "
                     "too small. Shall I test a larger one?")


def test_one_yes_shows_the_approval_and_not_another_question(backend, monkeypatch):  # noqa: F811
    got = talk(backend, monkeypatch, hesitant, ["why does checkout fail?", "Yes, test that on a copy first."])
    assert got["asked"] == ["test_change"] and got["ran"] == ["sub_1"]
    assert not any("can't start" in s for s in got["said"]) and got["said"][-1] == "It was tested."


def test_a_no_at_the_approval_starts_nothing_and_is_not_asked_again(backend, monkeypatch):  # noqa: F811
    got = talk(backend, monkeypatch, hesitant, ["why does checkout fail?", "Yes, test that on a copy first."], answer="reject")
    assert got["asked"] == ["test_change"] and got["ran"] == []


def test_a_model_that_still_will_not_is_left_alone_after_one_reminder(backend, monkeypatch):  # noqa: F811
    reminded = []

    def stubborn(messages):
        if "Call test_change" in str(messages[-1].content):
            reminded.append(1)
            return AIMessage("I would rather not.")
        return hesitant(messages)

    got = talk(backend, monkeypatch, stubborn, ["why does checkout fail?", "Yes, test it."])
    assert len(reminded) == 1 and got["ran"] == [] and got["said"][-1] == "I would rather not."


def test_the_reminder_is_not_kept_in_the_conversation(backend, monkeypatch):  # noqa: F811
    seen = []

    def watching(messages):
        seen.append([str(m.content) for m in messages if m.type == "human"])
        return hesitant(messages)

    talk(backend, monkeypatch, watching, ["why does checkout fail?", "Yes, test it.", "thanks"])
    assert not any("Call test_change" in s for s in seen[-1])


def test_a_proposal_says_what_comes_next(backend, monkeypatch):  # noqa: F811
    from sniffdog.agent import build_tools

    monkeypatch.setattr(backend, "ensure_agent", lambda who: None)
    monkeypatch.setattr(backend, "referee_submit", lambda payload, who: {"submission_id": "sub_1", "status": "awaiting_approval"})
    tool = next(t for t in build_tools(Session(backend=backend, cluster=fake_cluster()))[0] if t.__name__ == "propose_change")
    said = json.loads(asyncio.run(tool("shop", "checkout", "error_rate", "down", 15, "x", container="app", env={"A": "1"})))
    assert "test_change" in said["next"] and "asks the person" in said["next"]
