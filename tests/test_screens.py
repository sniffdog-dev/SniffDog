"""What the screens say when there is little to say: nothing they have not checked, nothing untrue, and a next step."""

import asyncio

import pytest
from typer.testing import CliRunner

from sniffdog import cli, tui

QUIET = {"window": {"words": "Last 24 hours", "seconds": 86400}, "casualties": [], "also_noticed": [], "still_dying": 0,
         "totals": {"workloads": 12, "restarts": 0}, "heading": [], "missing": []}
NOT_CONNECTED = {"ok": False, "problem": "No kubeconfig found, so no cluster is connected.",
                 "fix": "Run `sniffdog connect` to choose a cluster.", "now": 0.0, "current": ""}
SOLO = {"me": {"handle": "ana", "mode": "solo"}, "model": True}


def screen(*steps, size=(120, 34), tab=None):
    """The home screen after ``steps`` (each gets the app), as {widget id: its text}."""
    seen = {}

    async def go():
        app = tui.Home()
        app.refresh_all = lambda: None  # nothing is read from this machine
        async with app.run_test(size=size) as pilot:
            for step in steps:
                step(app)
            await pilot.pause()
            if tab:
                await pilot.press(tab)
                await pilot.pause()
            app._tick_bar()
            table = app.query_one("#now-table")
            seen["now"] = " ".join(str(c) for r in range(table.row_count) for c in table.get_row_at(r))
            for wid in ("bar", "now-head", "now-detail", "changes-detail", "fixes-detail", "inbox-detail", "team-body"):
                seen[wid] = str(app.query_one(f"#{wid}").render())

    asyncio.run(go())
    return seen


def show(brief):
    return lambda app: app._show_brief(brief)


def lists(out):
    return lambda app: app._show_lists(out)


def test_no_cluster_is_not_reported_as_a_quiet_one():
    seen = screen(show(NOT_CONNECTED))
    assert "nothing died" not in seen["now"] and "nothing was checked" in seen["now"]


def test_nothing_is_said_about_a_cluster_still_being_read():
    seen = screen(lists(SOLO), lambda app: app._fill_now())
    assert "nothing died" not in seen["now"] and "no cluster" not in seen["bar"]


def test_a_quiet_cluster_still_says_so():
    seen = screen(show({"ok": True, "b": dict(QUIET), "context": "prod", "now": 0.0}))
    assert "nothing died" in seen["now"] and "all quiet" in seen["bar"]


def test_no_cluster_is_said_once_with_the_key_that_connects_one():
    seen = screen(show(NOT_CONNECTED), lists(SOLO))
    assert seen["bar"].count("no cluster") == 1
    assert "sniffdog connect" not in seen["now-head"] and "o connects" in seen["now-head"]


def test_a_cluster_that_did_not_answer_keeps_its_own_advice():
    seen = screen(show({**NOT_CONNECTED, "problem": "The login has expired (context prod).",
                        "fix": "Run `aws sso login`.", "current": "prod"}))
    assert "aws sso login" in seen["now-head"]
    assert "prod" in seen["bar"] and "no cluster" not in seen["bar"]


@pytest.mark.parametrize("context", ["", "arn:aws:eks:eu-west-1:123456789012:cluster/production-main"])
def test_the_bar_never_ends_in_half_a_word(context):
    bar = screen(show({**NOT_CONNECTED, "current": context}), lists(SOLO), size=(80, 24))["bar"]
    assert len(bar) <= 76 and ("↻" not in bar or bar.rstrip().endswith("just now"))


def test_an_empty_tab_says_what_to_do_next():
    seen = screen(show({"ok": True, "b": dict(QUIET), "context": "prod", "now": 0.0}),
                  lambda app: app._show_changes([]), lists(SOLO))
    assert "a asks" in seen["now-detail"] and "t tries" in seen["changes-detail"]
    assert "a asks" in seen["fixes-detail"] and "watch" in seen["inbox-detail"]


def test_without_a_model_the_next_step_is_to_connect_one():
    seen = screen(show({"ok": True, "b": dict(QUIET), "context": "prod", "now": 0.0}), lists({**SOLO, "model": False}))
    assert "o connects a model" in seen["now-detail"] and "a asks" not in seen["now-detail"]


def test_working_alone_is_described_as_it_is():
    """Usage counts are sent unless turned off, and a cloud model reads the evidence: only the records stay here."""
    seen = screen(lists(SOLO))
    assert "nothing leaves" not in seen["team-body"] and "kept on this machine" in seen["team-body"]


def output(*args):
    r = CliRunner().invoke(cli.app, list(args))
    return r.exit_code, " ".join((r.output + (r.stderr if r.stderr_bytes is not None else "")).replace("│", " ").split())


def test_whoami_says_the_same(monkeypatch, tmp_path):
    class Alone:
        def whoami(self):
            return {"handle": "ana", "mode": "solo", "memory": str(tmp_path)}

    monkeypatch.setattr(cli, "get_backend", lambda: Alone())
    _, out = output("whoami")
    assert "nothing leaves" not in out and "kept on this machine" in out


@pytest.mark.parametrize("typed, meant", [("status", "brief"), ("check", "doctor"), ("diagnose", "ask"),
                                          ("init", "connect"), ("rollback", "undo"), ("ui", "home")])
def test_a_word_from_another_tool_is_pointed_at_ours(typed, meant):
    code, out = output(typed)
    assert code == 2 and f"'{meant}'" in out


def test_every_word_pointed_at_exists():
    known = set(cli._Commands.ALIASES) | {c for c in _names(cli.app)}
    assert {m for ms in cli._Commands.MEANT.values() for m in ms} <= known


def _names(app):
    from typer.main import get_command

    return get_command(app).commands


def test_an_unknown_word_says_where_the_list_is():
    code, out = output("zzzzzz")
    assert code == 2 and "No such command" in out and "sniffdog help" in out


def test_help_shows_the_few_commands_a_person_needs():
    _, out = output("--help")
    assert all(name in out for name in ("connect", "chat", "ask", "brief", "try", "doctor"))
    assert "unregister" not in out and "scorecard" not in out and "sniffdog help" in out


def test_help_as_a_command_lists_everything():
    code, out = output("help")
    assert code == 0
    for name, command in _names(cli.app).items():
        assert command.hidden or name in out, name


def test_help_for_one_command():
    code, out = output("help", "try")
    assert code == 0 and "undo timer" in out
    code, out = output("help", "referee")
    assert code == 0 and "promote" in out
    assert output("help", "zzzzzz")[0] == 2


def test_the_last_tick_of_the_bar_does_not_need_the_screen():
    from sniffdog import tui

    tui.Home()._tick_bar()  # not running, nothing on it: as when it is closing


def test_closing_while_a_row_is_being_highlighted_does_not_crash():
    """The message can arrive when the screen's parts are already gone."""
    from textual.widgets import DataTable

    async def go():
        app = tui.Home()
        app.refresh_all = lambda: None
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            table = app.query_one("#now-table", DataTable)
            event = DataTable.RowHighlighted(table, 0, None)
            await table.remove()
            app.highlighted(event)

    asyncio.run(go())
