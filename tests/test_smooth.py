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


# ── what a real session showed (the first recording of the new screens) ──────

def test_keys_pressed_before_the_question_was_shown_do_not_answer_it(monkeypatch):
    from sniffdog import typing_ahead

    order = []
    out = io.StringIO()
    chat = ui.ChatUI(Console(file=out, width=100, theme=ui.THEME), thread="s", handle="a", mode="local")
    monkeypatch.setattr(typing_ahead, "forget", lambda: order.append(("forget", "Ship it" in out.getvalue())))

    async def ask(_):
        order.append("ask")
        return "y"

    asyncio.run(chat.approve({"name": "ship_change", "description": "Ship it"}, ask))
    assert order == [("forget", True), "ask"]


def test_forgetting_drops_what_was_typed_and_never_fails(monkeypatch):
    import sys

    from sniffdog import typing_ahead

    if sys.platform == "win32":
        import msvcrt

        waiting = list("y\r")
        monkeypatch.setattr(msvcrt, "kbhit", lambda: bool(waiting))
        monkeypatch.setattr(msvcrt, "getwch", lambda: waiting.pop(0))
        monkeypatch.setattr("sys.stdin", NS(isatty=lambda: True, fileno=lambda: 0))
        typing_ahead.forget()
        assert waiting == []
    monkeypatch.setattr("sys.stdin", NS(isatty=lambda: False))
    typing_ahead.forget()
    with typing_ahead.unseen():
        pass


@pytest.mark.parametrize("name,text,said", [
    ("propose_change", '{\n "submission_id": "sub_1",\n "sentence": "Ready to test on a copy."\n}', "Ready to test on a copy."),
    ("what_died", '{"headline": "Last 3 hours", "casualties": [{"ref": "shop/web", "headline": "OOMKilled 6 times"}, {}]}',
     "shop/web: OOMKilled 6 times (+1 more)"),
    ("what_died", '{"headline": "Last 3 hours", "casualties": []}', "nothing died"),
    ("plan_fixes", '{"recalled": [], "proposals": [{"fix_class": "memory_limit"}, {"fix_class": "restart"}]}',
     "2 possible fixes: memory limit, restart"),
    ("plan_fixes", '{"proposals": []}', "no fix in the runbooks for this"),
    ("check_cluster", '{"findings": [{"title": "DNS is down"}]}', "DNS is down"),
    ("list_incidents", "[]", "none"), ("list_fixes", '[{"id": 1}, {"id": 2}]', "2 found"),
    ("test_change", '{\n "deep": {"sentence": "Proven: memory fell 67%."},\n "cut off', "Proven: memory fell 67%."),
    ("other", '{\n "a": 1,\n "b": 2\n}', "done")])
def test_a_result_is_said_in_words_and_never_as_a_bracket(name, text, said):
    assert ui.summarize_result(name, text) == said


def test_a_tool_that_answers_with_an_error_did_not_go_well():
    assert ui.problem_of('{"error": "no incident am-1"}') == "no incident am-1"
    assert ui.problem_of('{"error": null, "sentence": "x"}') is None


def test_every_tool_reads_as_something_a_person_would_do():
    assert ui.call_line("was_it_me", {"namespace": "shop", "deployment": "web", "hours": 3}) == \
        "did the last rollout of shop/web cause this"
    assert ui.call_line("check_cluster", {}) == "check the cluster"
    assert ui.call_line("check_cluster", {"area": "control_plane"}) == "check the cluster: control plane"


def test_the_spinner_stays_on_one_line():
    chat = ui.ChatUI(Console(file=io.StringIO(), width=60, theme=ui.THEME), thread="s", handle="a", mode="local")
    chat.turn_started()
    chat._began -= 75
    chat.tool("promql_query", {"query": "max by (pod) (container_memory_working_set_bytes{namespace='shop'})"}, "a")
    said = chat._spinner_text().plain
    assert len(said) <= 57 and "……" not in said and said.endswith("1m 15s · ctrl-c stops")


def test_a_long_title_is_wrapped_and_not_cut():
    from sniffdog import looks

    out = io.StringIO()
    title = "2 of 2 pods of Deployment shop/checkout keep running out of memory since a new ReplicaSet appeared"
    looks.card(Console(file=out, width=60, theme=ui.THEME), {"title": title, "why": "w", "also": [], "next": "", "command": "",
                                                            "severity": "broken"})
    assert title in " ".join(out.getvalue().replace("│", " ").split())


def test_the_agent_offers_the_next_step_instead_of_a_command():
    assert "offer to do the next step yourself" in " ".join(agent.SYSTEM_PROMPT.split())


def test_starting_does_not_load_what_only_some_commands_need():
    """Every command pays for what the CLI imports. These cost about 0.3 s together."""
    import subprocess
    import sys
    from pathlib import Path

    heavy = ("httpx", "pydantic", "kubernetes", "langchain_core", "textual", "prompt_toolkit", "markdown_it")
    code = f"import sys, sniffdog.cli; print([m for m in {heavy!r} if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).parents[1])
    assert out.stdout.strip() == "[]", out.stdout + out.stderr[-500:]
