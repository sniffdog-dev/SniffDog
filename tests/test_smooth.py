"""Nothing to wait for that could be ready, and nothing that throws you out: stopping an answer, warming up, progress."""

import asyncio
import io
import os
import signal
import sys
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
    monkeypatch.setattr(agent, "model_chain", lambda m, **kw: NS(primary=None, fallbacks=[], primary_spec="x"))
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
    """As a terminal does it: the signal goes to the program, not to one of its threads."""
    press = (lambda: signal.raise_signal(signal.SIGINT)) if sys.platform == "win32" else (lambda: os.kill(os.getpid(), signal.SIGINT))
    threading.Timer(after, press).start()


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


def test_ctrl_c_at_an_approval_starts_nothing():
    out = io.StringIO()
    chat = ui.ChatUI(Console(file=out, width=100, theme=ui.THEME), thread="s", handle="a", mode="local")

    async def pressed(_):
        raise KeyboardInterrupt

    assert asyncio.run(chat.approve({"name": "ship_change", "description": "Ship it"}, pressed))["type"] == "reject"
    assert "nothing was started" in out.getvalue() and "approved" not in out.getvalue()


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
    from pathlib import Path

    heavy = ("httpx", "pydantic", "kubernetes", "langchain_core", "textual", "prompt_toolkit", "markdown_it")
    code = f"import sys, sniffdog.cli; print([m for m in {heavy!r} if m in sys.modules])"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(cli.__file__).parents[1])
    assert out.stdout.strip() == "[]", out.stdout + out.stderr[-500:]


# ── the test, live in the chat ───────────────────────────────────────────────

RACE = {"id": "sub_1", "phase": "running", "metric": "memory_usage", "workload": "shop/checkout",
        "points": [{"t": i * 5.0, "fix": v, "same": 88.0} for i, v in enumerate((88, 60, 30, 15.2))]}


def chat_with_a_test(monkeypatch, race, width=100):
    from sniffdog import race as race_mod

    monkeypatch.setattr(race_mod, "find", lambda sid: race if sid == "sub_1" else None)
    chat = ui.ChatUI(Console(file=io.StringIO(), width=width, theme=ui.THEME), thread="s", handle="a", mode="local")
    chat.turn_started()
    chat.tool("test_change", {"submission_id": "sub_1"}, "c1")

    async def yes(_):
        return "y"

    asyncio.run(chat.approve({"name": "test_change", "description": "Test", "args": {"submission_id": "sub_1"}}, yes))
    return chat


@pytest.mark.parametrize("width", [50, 100])
def test_while_a_test_runs_both_copies_are_drawn(monkeypatch, width):
    chat = chat_with_a_test(monkeypatch, RACE, width)
    first, fixed, same, note = chat._spinner_text().plain.split("\n")
    assert "testing" in first and "15.2%" in fixed and "88%" in same and "with the fix" in fixed and "unchanged" in same
    assert "not the verdict" in note and "of the limit" in note
    assert all(len(line) < width for line in (first, fixed, same, note))
    chat.result("test_change", '{"sentence": "Proven"}', "c1")
    assert chat._spinner_text().plain == "thinking…"


def test_before_there_are_readings_it_says_what_the_copies_do(monkeypatch):
    chat = chat_with_a_test(monkeypatch, {**RACE, "phase": "copies are starting", "points": []})
    assert "the copies are starting" in chat._spinner_text().plain


def test_a_test_that_cannot_be_followed_is_still_called_a_test(monkeypatch):
    chat = chat_with_a_test(monkeypatch, None)
    assert chat._spinner_text().plain.startswith("testing")


def test_a_damaged_race_never_stops_the_chat(monkeypatch):
    chat = chat_with_a_test(monkeypatch, {"points": [{"t": 1}], "phase": 3})
    assert chat._spinner_text().plain.startswith("testing")


def test_the_agent_is_told_what_the_readings_are_measured_in():
    async def call(fn, *a, **k):
        return fn(*a, **k)

    session = NS(call=call, notes=None, cluster=NS(), in_vain={}, backend=NS(referee_approve=lambda sid: {"sentence": "Proven", "metric": "memory_usage"}))
    tools, _ = agent.build_tools(session)
    said = asyncio.run(next(t for t in tools if t.__name__ == "test_change")("sub_1"))
    assert "% of limit" in said


@pytest.mark.parametrize("name,text,said", [
    ("propose_change", '{"submission_id": "s", "status": "awaiting_approval"}', "ready to test, once you approve it"),
    ("plan_fixes", '{"proposals": [{"fix_class": null, "actions": [{"kind": "patch_memory_limit"}]}, '
                   '{"fix_class": null, "actions": [{"kind": "restart_rollout"}]}]}',
     "2 possible fixes: patch memory limit, restart rollout")])
def test_more_results_in_words(name, text, said):
    assert ui.summarize_result(name, text) == said


def test_a_result_stays_on_its_line():
    out = io.StringIO()
    chat = ui.ChatUI(Console(file=out, width=60, theme=ui.THEME), thread="s", handle="a", mode="local")
    chat.tool("recall", {"query": "x"}, "a")
    chat.result("recall", "a long note about what happened " * 9, "a")
    assert len(out.getvalue().strip().splitlines()) == 2


def test_a_crash_reads_like_every_other_finding():
    from sniffdog import looks

    t = looks.of_casualty({"ref": "shop/web", "headline": "OOMKilled 6 times", "still_dying": False, "cause": "OOMKilled",
                           "change": {"words": ["image 1.4 → 1.5"], "minutes_before": 12}, "next_step": "sniffdog tune shop/web",
                           "next_note": "finds the limit it needs"})
    assert t["title"] == "shop/web: OOMKilled 6 times" and t["command"] == "sniffdog tune shop/web"
    assert t["next"] == "finds the limit it needs" and "image 1.4 → 1.5" in t["why"] and t["severity"] == "died"


# ── a real terminal ──────────────────────────────────────────────────────────

IN_A_TERMINAL = """
import asyncio, os, sys
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from sniffdog import agent, backends, cli, doctor, llm
from pathlib import Path
backends.HOME = agent.HOME = Path(sys.argv[1])
llm.plan_chain = lambda specs: (["anthropic:x"], [], [])
llm.effective_chain = lambda *a: ["anthropic:x"]
doctor.preflight = lambda: []
cli._register_first_run = lambda: None
cli.get_backend = lambda: NS(whoami=lambda: {"handle": "ana", "mode": "local"})
agent.model_chain = lambda m, **kw: NS(primary=None, fallbacks=[], primary_spec="x")
agent.build_agent = lambda *a, **k: None
agent.Session = lambda **k: NS()
@asynccontextmanager
async def nothing():
    yield None
agent.checkpointer_cm = nothing
async def turn(_agent, _thread, text, **k):
    if text.startswith("slow"):
        print("WORKING", flush=True)
        await asyncio.sleep(1.5)  # the test types ahead now
    if "change" in text:
        said = await k["approve"]({"name": "ship_change", "description": "Ship it"})
        k["on_message"]("DECISION " + said["type"])
        if said["type"] == "approve":
            print("WORKING", flush=True)
            await asyncio.sleep(30)
    k["on_message"]("ANSWERED " + text.split()[-1])
agent.turn = turn
cli.chat(model=None, resume=None, first=None)
print("LEFT")
"""


@pytest.mark.skipif(sys.platform == "win32", reason="needs a Unix terminal")
def test_in_a_real_terminal(tmp_path):
    """The keys as a person presses them: Ctrl-C after an approval, and a "y" typed before the question was shown."""
    import pty
    import select
    from pathlib import Path

    (tmp_path / "chat.py").write_text(IN_A_TERMINAL, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1]), "TERM": "xterm", "PROMPT_TOOLKIT_NO_CPR": "1"}
    pid, fd = pty.fork()
    if pid == 0:
        os.execve(sys.executable, [sys.executable, str(tmp_path / "chat.py"), str(tmp_path)], env)
    seen = [""]

    def until(words, seconds=20):
        end = time.monotonic() + seconds
        while words not in seen[0]:
            assert time.monotonic() < end, f"no {words!r} in: {seen[0][-1500:]}"
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    seen[0] += os.read(fd, 65536).decode("utf-8", "replace")
                except OSError:
                    break
        before, _, seen[0] = seen[0].partition(words)
        return before

    try:
        until("›")
        os.write(fd, b"the change\r")
        until("approve?")
        os.write(fd, b"y\r")
        until("DECISION approve")
        until("WORKING")
        time.sleep(0.5)
        os.write(fd, b"\x03")  # Ctrl-C, after a prompt has come and gone
        until("stopped", 5)
        os.write(fd, b"slow change\r")
        until("WORKING")
        os.write(fd, b"y\r")  # too early: nothing has been asked yet
        assert "y\r\n" not in until("approve?")  # and it isn't written into the output either
        time.sleep(1)
        assert "DECISION" not in seen[0]
        os.write(fd, b"\x03")
        until("DECISION reject")
        until("ANSWERED change")
        os.write(fd, b"/exit\r")
        until("LEFT")
    finally:
        os.close(fd)
        os.waitpid(pid, 0)
