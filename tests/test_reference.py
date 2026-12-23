import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from sniffdog.reference import NOTES, notes_for, reference_notes

from .test_agent import Policy, backend, call, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)


@pytest.mark.parametrize("seen,title", [
    ("0/3 nodes are available: 3 node(s) had untolerated taint {gpu: true}.", "Untolerated taint"),
    ("Warning FailedScheduling ... 3 Insufficient cpu.", "Not enough room on the nodes"),
    ("Failed to pull image: unauthorized: authentication required", "Registry refused the pull"),
    ("manifest unknown: manifest tagged by v9 is not found", "Image tag not found"),
    ('Error: secret "db" not found  reason: CreateContainerConfigError', "Missing Secret or ConfigMap"),
    ("Last State: Terminated  Reason: OOMKilled  Exit Code: 137", "Killed for memory"),
    ("pod has unbound immediate PersistentVolumeClaims", "Volume claim not bound"),
    ('failed calling webhook "v.example.com": context deadline exceeded', "Admission webhook unreachable"),
])
def test_an_error_on_screen_brings_its_note(seen, title):
    assert title in [n.title for n in notes_for(seen)]


def test_ordinary_output_brings_nothing_and_at_most_two_notes_come():
    assert notes_for("NAME  READY  STATUS\napi-1  1/1  Running") == []
    everything = "OOMKilled Insufficient memory manifest unknown had untolerated taint"
    assert len(notes_for(everything)) == 2


def test_every_note_is_short_and_says_where_it_comes_from():
    for note in NOTES:
        assert len(note.text) <= 320 and note.url.startswith("https://kubernetes.io/docs/"), note.title


def _call(result, earlier=()):
    request = SimpleNamespace(state={"messages": list(earlier)}, tool_call={"name": "k8s_describe", "id": "1"})
    reply = ToolMessage(content=result, tool_call_id="1", name="k8s_describe")
    return reference_notes().wrap_tool_call(request, lambda r: reply)


def test_the_note_is_attached_to_the_tool_result_once_per_conversation():
    first = _call("Reason: OOMKilled")
    assert first.content.startswith("Reason: OOMKilled") and "Killed for memory" in first.content
    assert first.tool_call_id == "1"
    again = _call("Reason: OOMKilled", earlier=[first])
    assert again.content == "Reason: OOMKilled"
    assert _call("all healthy").content == "all healthy"


@pytest.mark.parametrize("spec,noted", [("local:bloodhound-agent:latest", True), ("groq:openai/gpt-oss-120b", False)])
def test_only_a_local_model_gets_the_notes(spec, noted, backend):  # noqa: F811
    from langgraph.checkpoint.memory import InMemorySaver

    from sniffdog.agent import Session, build_agent

    seen = {}

    def decide(messages):
        results = tool_results(messages)
        if not results:
            return call("k8s_logs", pod="api-1", namespace="shop")
        seen.update(results)
        return AIMessage(content="done")

    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        primary_spec=spec)
    asyncio.run(agent.ainvoke({"messages": [("user", "why?")]}, {"configurable": {"thread_id": spec}}))
    assert ("Kubernetes reference: Killed for memory." in seen["k8s_logs"]) is noted
