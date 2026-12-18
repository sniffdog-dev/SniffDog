"""Nothing to wait for that could be ready, and nothing that throws you out: stopping an answer, warming up, progress."""

import asyncio
import io
import signal
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS

import pytest
from rich.console import Console

from sniffdog import agent, checkup, cli, doctor, llm, ui


@pytest.fixture
def session(monkeypatch, capsys):
    """A chat with piped input and a scripted agent. ``run(turn, *lines)`` returns what was shown."""
    monkeypatch.setattr(llm, "plan_chain", lambda specs: (["anthropic:x"], [], []))
    monkeypatch.setattr(llm, "effective_chain", lambda *a: ["anthropic:x"])
    monkeypatch.setattr(doctor, "preflight", lambda: [])
    monkeypatch.setattr(cli, "_register_first_run", lambda: None)
    monkeypatch.setattr(cli, "get_backend", lambda: NS(whoami=lambda: {"handle": "ana", "mode": "local"}))
    monkeypatch.setattr(agent, "model_chain", lambda m: NS(primary=None, fallbacks=[], primary_spec="x"))
    monkeypatch.setattr(agent, "build_agent", lambda *a, **k: None)
    monkeypatch.setattr(agent, "Session", lambda **k: NS())

    @asynccontextmanager
    async def nothing():
        yield None

    monkeypatch.setattr(agent, "checkpointer_cm", nothing)
    out = io.StringIO()
    monkeypatch.setattr(cli, "console", Console(file=out, width=120, theme=ui.THEME, highlight=False))

    def run(turn, *lines):
        left = iter([*lines, "/exit"])
        monkeypatch.setattr("sys.stdin", NS(isatty=lambda: False, readline=lambda: next(left, "") + "\n"))
        monkeypatch.setattr(agent, "turn", turn)
        cli.chat(model=None, resume=None, first=None)
        return out.getvalue()

    return run


def ctrl_c(after=0.2):
    threading.Timer(after, lambda: signal.raise_signal(signal.SIGINT)).start()


def test_ctrl_c_stops_the_answer_and_not_the_chat(session):
    asked = []

    async def turn(_agent, _thread, text, **k):
        asked.append(text)
        if len(asked) == 1:
            ctrl_c()
            await asyncio.sleep(10)
        k["on_message"](f"answer to {text}")

    before = signal.getsignal(signal.SIGINT)
    start = time.monotonic()
    out = session(turn, "why?", "and now?")
    assert asked == ["why?", "and now?"] and "answer to and now?" in out and "answer to why?" not in out
    assert "stopped" in out and time.monotonic() - start < 8
    assert signal.getsignal(signal.SIGINT) is before


def test_stopping_while_a_test_runs_says_that_the_test_goes_on(session):
    async def turn(_agent, _thread, text, **k):
        k["on_tool"]("test_change", {"submission_id": "sub_1"}, "c1")
        assert (await k["approve"]({"name": "test_change", "description": "Test it"}))["type"] == "approve"
        ctrl_c()
        await asyncio.sleep(10)

    out = session(turn, "test it", "y")
    assert "goes on" in out and "/fixes" in out


def test_ctrl_c_at_an_approval_is_a_no():
    out = io.StringIO()
    chat = ui.ChatUI(Console(file=out, width=100, theme=ui.THEME), thread="s", handle="a", mode="local")

    async def pressed(_):
        raise KeyboardInterrupt

    assert asyncio.run(chat.approve({"name": "ship_change", "description": "Ship it"}, pressed))["type"] == "reject"
    assert "rejected" in out.getvalue()


def test_the_spinner_counts_the_seconds_and_says_how_to_stop(monkeypatch):
    chat = ui.ChatUI(Console(file=io.StringIO(), width=100, theme=ui.THEME), thread="s", handle="a", mode="local")
    chat.turn_started()
    assert chat._spinner_text().plain == "thinking…"
    chat._began -= 12
    assert chat._spinner_text().plain == "thinking… 12s · ctrl-c stops"


def test_what_the_chat_needs_is_made_ready_while_the_finding_is_read(monkeypatch):
    calls = []
    monkeypatch.setattr(doctor, "preflight", lambda: calls.append(1) or ["checked"])
    cli.warm_up()
    assert cli._checks() == ["checked"] and calls == [1]  # the chat takes what was prepared...
    assert cli._checks() == ["checked"] and calls == [1, 1]  # ...once
    cli.warm_up()
    cli._WARM["at"] -= 3600
    assert cli._checks() == ["checked"] and len(calls) == 4  # an hour later it looks again


def test_a_failed_warm_up_is_not_seen(monkeypatch):
    def broken():
        raise RuntimeError("no")

    monkeypatch.setattr(doctor, "preflight", broken)
    cli.warm_up()
    assert cli._checks() == []


def test_the_look_says_how_far_it_is(monkeypatch):
    monkeypatch.setattr(checkup.kube, "get_json", lambda api, path, **k: {"gitVersion": "v1", "items": []})
    monkeypatch.setattr(checkup.kube, "request", lambda *a, **k: (200, b""))
    seen = []
    checkup.snapshot(NS(api=None), reading=lambda done, total: seen.append((done, total)))
    total = len(checkup.RESOURCES)
    assert sorted(seen) == [(i, total) for i in range(1, total + 1)]
