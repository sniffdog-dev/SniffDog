"""`sniffdog ask`: what a person who runs one question sees, in the order it happens."""

import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from sniffdog import agent, doctor

runner = CliRunner()


@pytest.fixture()
def scripted(monkeypatch):
    """The agent's turn replaced by a script of what it says and calls, in order (no model, no cluster)."""
    steps, answers, built = [], [], {}
    monkeypatch.setattr(agent, "model_chain",
                        lambda spec=None, **kw: SimpleNamespace(primary=object(), fallbacks=[], primary_spec="scripted:x", specs=["scripted:x"]))
    monkeypatch.setattr(agent, "build_agent", lambda *a, **k: built.update(k) or object())

    @asynccontextmanager
    async def no_saver():
        yield None

    monkeypatch.setattr(agent, "checkpointer_cm", no_saver)
    monkeypatch.setattr(doctor, "preflight", lambda: [])
    from backend.harness import kube

    monkeypatch.setattr(kube, "current_context", lambda: "test")

    async def turn(_agent, _thread, _text, *, approve, on_message, on_tool=None, **_kw):
        for kind, payload in steps:
            if kind == "say":
                on_message(payload)
            elif kind == "tool":
                on_tool(*payload)
            else:
                answers.append(await approve({"name": payload[0], "args": payload[1]}))

    monkeypatch.setattr(agent, "turn", turn)
    return SimpleNamespace(steps=steps, answers=answers, built=built)


INVESTIGATION = [
    ("say", "I'll look at the pods first."),
    ("tool", ("k8s_get", {"kind": "pods", "namespace": "shop"})),
    ("say", "The logs say why."),
    ("tool", ("k8s_logs", {"pod": "checkout-1", "namespace": "shop"})),
    ("say", "**What is wrong:** the cache is far too big.\n\n- Set `CACHE_MB=128` on the app container."),
]


def test_the_agents_notes_show_in_order_with_its_tool_calls_and_the_answer_is_formatted(scripted):
    """Seen in the first recorded run: every note the agent wrote came out together after all its tool calls, and
    the answer showed its markdown (** and backticks) raw."""
    from sniffdog.cli import app

    scripted.steps += INVESTIGATION
    out = runner.invoke(app, ["ask", "why is checkout near its memory limit?"]).output
    order = [out.index(s) for s in ("I'll look at the pods first.", "kubectl get pods -n shop", "The logs say why.",
                                    "kubectl logs checkout-1 -n shop", "What is wrong:")]
    assert order == sorted(order), out
    assert "**" not in out and "`CACHE_MB=128`" not in out and "CACHE_MB=128" in out
    assert out.count("What is wrong:") == 1


def test_with_json_the_transcript_is_the_only_thing_on_standard_output(scripted):
    from sniffdog.cli import app

    scripted.steps += INVESTIGATION
    r = runner.invoke(app, ["ask", "why?", "--json"])
    rows = json.loads(r.stdout)
    assert [t["assistant"] for t in rows if "assistant" in t][-1].startswith("**What is wrong:**")
    assert "The logs say why." in r.stderr and "kubectl get pods -n shop" in r.stderr  # progress, in order


def test_a_change_that_needs_approval_is_not_reported_as_the_persons_refusal(scripted):
    """Seen in the first recorded run: the agent told the person "You rejected the test" when nobody had been asked."""
    from sniffdog.cli import app

    scripted.steps += [("approve", ("test_change", {"submission_id": "sub_82f3a24d1cda"}))]
    runner.invoke(app, ["ask", "fix it"])
    told = scripted.answers[0]["message"]
    assert "sniffdog referee approve sub_82f3a24d1cda" in told
    assert "nobody" in told.lower() and "not refused" in told.lower()


def test_the_agent_is_told_a_one_off_run_cannot_be_answered(scripted):
    """Seen in the second recorded run: `sniffdog ask` ended with "Shall I go ahead with the test?"."""
    from sniffdog.cli import app

    runner.invoke(app, ["ask", "fix it"])
    told = scripted.built["environment"]
    assert "cannot reply" in told and "sniffdog referee approve" in told


def test_the_agent_is_given_the_real_commands_instead_of_guessing_them():
    """Seen in the third recorded run: the answer said `sniffdog referee ship <id>`, which does not exist."""
    from sniffdog.cli import referee_app

    real = {c.name or c.callback.__name__.replace("_", "-") for c in referee_app.registered_commands}
    named = set(re.findall(r"sniffdog referee ([a-z-]+)", agent.SYSTEM_PROMPT))
    assert {"approve", "promote"} <= named <= real, (named, real)
