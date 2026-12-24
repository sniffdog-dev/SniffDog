"""Finishing what a person types: names and ids they would have to look up, and the next thing to say. Never at an approval."""

import asyncio
import json
import subprocess
import time

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from backend.harness import programs
from sniffdog import suggest

from .test_adaptive_memory import CACHE, MORE, finished, memory  # noqa: F401  (memory is a fixture)

RIGHT, TAB, ENTER = "\x1b[C", "\t", "\r"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    import sniffdog.backends as b

    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", "prod")
    return tmp_path / "home"


def seen():
    suggest.keep_names("prod", [("shop", "checkout"), ("shop", "inventory"), ("pay", "ledger")], ["shop/checkout"], whole=True)


def offered(box, text):
    return [(c.text, c.display_meta_text) for c in box.completer.get_completions(Document(text), CompleteEvent())]


def grey(box, text):
    s = box.auto_suggest.get_suggestion(None, Document(text))
    return text + s.text if s else ""


def typed(box, keys):
    """What is sent when these keys are pressed in the real input box."""
    async def go():
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                session = box.session()
                answer = asyncio.ensure_future(session.prompt_async("› "))
                for key in keys:
                    await asyncio.sleep(0.05)  # a person's keys do not arrive in one piece
                    pipe.send_text(key)
                return await asyncio.wait_for(answer, 10)
    return asyncio.run(go())


# ── what is offered while typing ─────────────────────────────────────────────

def test_commands_come_with_what_they_do():
    got = dict(offered(suggest.Box("prod"), "/f"))
    assert set(got) == {"/forget", "/fixes", "/fix"} and got["/fixes"].startswith("the fix tracker")
    assert "/scorecard" in dict(offered(suggest.Box("prod"), "/score"))


def test_an_id_a_command_needs_is_offered_with_what_it_is(memory):  # noqa: F811
    from sniffdog.memory import Notes

    finished(memory, "a", CACHE, "confirmed", promotion="applied")
    note = Notes().add("checkout is owned by payments", "prod")
    box = suggest.Box("prod")
    [(sid, what)] = offered(box, "/verdict ")
    assert sid == "sub_a" and "CACHE_MB=100" in what and "shop/checkout" in what
    assert offered(box, "/forget n_") == [(note["id"], "checkout is owned by payments")]
    assert ("adaptive", "") in [(t, "") for t, _ in offered(box, "/thinking a")]


def test_a_service_is_offered_while_a_question_is_typed():
    seen()
    box = suggest.Box("prod")
    assert offered(box, "why is che")[0][0] == "checkout" and "shop" in offered(box, "why is che")[0][1]
    assert offered(box, "look at shop/")[0][0].startswith("shop/")
    assert offered(box, "why is ch") == [] and offered(box, "check it") == []  # not over ordinary words
    assert offered(suggest.Box("staging"), "why is che") == []  # another cluster's names stay there


def test_names_from_one_namespace_do_not_push_out_the_others():
    seen()
    suggest.keep_names("prod", [("shop", "cart")], [], whole=False)
    names = suggest.names("prod")
    assert ["pay", "ledger"] in names["workloads"] and ["shop", "cart"] in names["workloads"]


# ── the grey words ───────────────────────────────────────────────────────────

def test_grey_words_finish_a_question_about_what_is_broken_now():
    seen()
    assert grey(suggest.Box("prod"), "why is") == "why is checkout failing, and what would fix it?"


def test_grey_words_finish_what_was_asked_before(home):
    box = suggest.Box("prod")
    box.asked("show me the slowest endpoints of ledger")
    assert grey(box, "show me") == "show me the slowest endpoints of ledger" and grey(box, "s") == ""


@pytest.mark.parametrize("tool,result,first", [
    ("propose_change", {"submission_id": "sub_1", "status": "awaiting_approval"}, "test it on a copy"),
    ("propose_change", {"status": "not_proposed"}, "what else could fix it?"),
    ("test_change", {"verdict": {"words": "proven", "deployment": "checkout"}}, "ship it"),
    ("test_change", {"verdict": {"words": "weak proof"}}, "what could still make it fail?"),
    ("test_change", {"verdict": {"words": "not proven"}}, "what else could fix it?"),
    ("test_change", {"verdict": {"words": "made things worse"}}, "what else could fix it?"),
    ("ship_change", {"promotion": "applied"}, "is it healthy now?"),
    ("ship_change", {"promotion": "rolled_back"}, "why was it put back?"),
])
def test_the_next_step_follows_from_what_happened(tool, result, first):
    box = suggest.Box("prod")
    box.happened(tool, json.dumps(result, indent=1))
    assert box.steps()[0] == first


def test_shipping_is_never_the_first_thing_offered_without_proof():
    for words in ("weak proof", "not proven", "couldn't tell", "made things worse", "blocked"):
        box = suggest.Box("prod")
        box.happened("test_change", json.dumps({"verdict": {"words": words}}))
        assert box.steps()[0] != "ship it"


def test_an_old_step_is_not_offered_after_the_talk_moved_on():
    box = suggest.Box("prod")
    box.happened("test_change", json.dumps({"verdict": {"words": "proven"}}))
    box.asked("what is the weather in the cluster")
    assert "ship it" not in box.steps()


# ── the keys ─────────────────────────────────────────────────────────────────

def test_tab_takes_the_next_step_and_again_takes_the_one_after():
    box = suggest.Box("prod")
    box.happened("test_change", json.dumps({"verdict": {"words": "proven"}}))
    assert typed(box, [TAB, ENTER]) == "ship it"
    assert typed(box, [TAB, TAB, ENTER]) == "show me the proof"
    assert typed(box, [RIGHT, ENTER]) == "ship it"


def test_enter_alone_sends_nothing_that_was_only_offered():
    seen()
    box = suggest.Box("prod")
    box.happened("test_change", json.dumps({"verdict": {"words": "proven"}}))
    assert typed(box, [ENTER]) == ""
    assert typed(box, ["why is che", ENTER]) == "why is che"


def test_tab_takes_the_grey_words():
    seen()
    assert typed(suggest.Box("prod"), ["why is", TAB, ENTER]) == "why is checkout failing, and what would fix it?"


def test_an_approval_offers_and_finishes_nothing():
    from sniffdog.cli import typed_answer

    async def go():
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                answer = asyncio.ensure_future(typed_answer("approve? › "))
                for key in ("y", TAB, RIGHT, "\x7f", "\x7f", "n", ENTER):
                    await asyncio.sleep(0.05)
                    pipe.send_text(key)
                return await asyncio.wait_for(answer, 10)

    suggest.Box("prod").asked("yes, ship it")
    assert asyncio.run(go()).strip() == "n"


# ── a mistyped command, and Tab in the shell ─────────────────────────────────

def test_a_mistyped_command_names_the_one_that_was_meant(capsys):
    from sniffdog.cli import _slash

    _slash(None, "/fixs", "")
    assert "did you mean /fix" in capsys.readouterr().out


def test_tab_in_the_shell_offers_only_what_the_command_can_take(memory):  # noqa: F811
    finished(memory, "ok", CACHE, "confirmed")
    finished(memory, "bad", MORE, "refuted")
    assert suggest.shell_shippable("") == []
    memory._db.execute("INSERT INTO referee_submissions(id, agent, contract_id, namespace, deployment, payload, status, reason, "
                       "verification, guardrails_unchecked, created_at) VALUES "
                       "('sub_ok','claude','ok','shop','checkout','{}','confirmed','','causal','[]',?),"
                       "('sub_wait','claude','bad','shop','checkout','{}','awaiting_approval','','causal','[]',?)",
                       (time.time(), time.time()))
    assert [i for i, _ in suggest.shell_shippable("")] == ["sub_ok"]
    assert [i for i, _ in suggest.shell_waiting("sub")] == ["sub_wait"]
    seen()
    assert [i for i, _ in suggest.shell_workloads("shop/c")] == ["shop/checkout"]
    assert [i for i, _ in suggest.shell_workloads("led")] == ["pay/ledger"]
    assert suggest.shell_namespaces("p") == ["pay"]


def test_tab_works_without_any_record():
    for fn in (suggest.shell_fixes, suggest.shell_waiting, suggest.shell_shippable, suggest.shell_submissions, suggest.shell_notes,
               suggest.shell_workloads, suggest.shell_namespaces):
        assert list(fn("")) == []


def test_every_argument_that_is_an_id_or_a_name_completes():
    import typer

    from sniffdog.cli import app

    root = typer.main.get_command(app)
    for path, arg in (("fix", "contract_id"), ("review", "contract_id"), ("assign", "contract_id"), ("comment", "contract_id"),
                      ("referee approve", "submission_id"), ("referee promote", "submission_id"), ("referee reject", "submission_id"),
                      ("referee status", "submission_id"), ("memory forget", "note_id"), ("tune", "target"), ("help", "command"),
                      ("try", "namespace"), ("brief", "namespace"), ("tune", "namespace")):
        cmd = root
        for name in path.split():
            cmd = cmd.commands[name]
        param = next(p for p in cmd.params if p.name == arg)
        assert param._custom_shell_complete is not None, f"{path} {arg}"


# ── typos, kubectl's own completion, and the home screen ─────────────────────

def test_a_typo_still_finds_the_service_and_the_command():
    seen()
    box = suggest.Box("prod")
    assert offered(box, "why is chekout")[0][0] == "checkout"
    assert offered(box, "look at inventroy")[0][0] == "inventory"
    assert "/scorecard" in dict(offered(box, "/scorcard")) and offered(box, "what is the latest") == []


def test_the_exact_start_of_a_name_comes_before_a_guess():
    suggest.keep_names("prod", [("shop", "chart"), ("shop", "chartmuseum"), ("shop", "charts-api")], [], whole=True)
    assert offered(suggest.Box("prod"), "charts")[0][0] == "charts-api"


@pytest.fixture()
def kubectl(monkeypatch):
    ran = []

    def run(cmd, timeout, env=None):
        ran.append((cmd, timeout))
        return subprocess.CompletedProcess(cmd, 0, stdout="deployment.apps/checkout\tshop\ndeployment.apps/cart\n:4\n", stderr="x")

    monkeypatch.setattr(programs, "run", run)
    monkeypatch.setattr("backend.harness.programs.find", lambda name, path=None: f"/usr/bin/{name}")  # a machine may have none
    return ran


def test_the_command_to_try_is_finished_by_kubectl_itself(kubectl):
    got = suggest.kubectl_words(["kubectl", "-n", "shop", "set", "env"], "deploy/c")
    assert got == [("deployment.apps/checkout", "shop"), ("deployment.apps/cart", "")]
    [(cmd, timeout)] = kubectl
    assert cmd[1:] == ["__complete", "-n", "shop", "set", "env", "deploy/c"] and timeout <= 3


def test_nothing_but_kubectl_is_ever_started_to_finish_a_word(kubectl):
    assert suggest.kubectl_words([], "kub") == [("kubectl", "the change to try")]
    assert suggest.kubectl_words(["rm", "-rf"], "/") == [] and suggest.kubectl_words(["./kubectl"], "x") == []
    assert kubectl == []


def test_a_slow_or_missing_kubectl_finishes_nothing(monkeypatch):
    def slow(cmd, timeout, env=None):
        raise subprocess.TimeoutExpired(cmd, 3)

    monkeypatch.setattr(programs, "run", slow)
    assert suggest.kubectl_words(["kubectl", "get"], "po") == []


def answer(keys, **kw):
    """What the home screen's question box gives back after these keys, and what its list showed before the last one."""
    from textual.app import App

    from sniffdog.tui import Ask

    got, listed = [], []

    class Screen(App):
        def on_mount(self):
            self.push_screen(Ask("Ask the agent", [("q", "your question", "")], box=suggest.Box("prod", commands=False), **kw), got.append)

    async def go():
        from textual_autocomplete import AutoComplete

        app = Screen()
        async with app.run_test(size=(100, 30)) as pilot:
            for key in keys:
                await pilot.pause()
                found = list(app.screen.query(AutoComplete))
                listed.append([str(o.value) for o in found[0].option_list.options] if found and found[0].display else [])
                await pilot.press(key)
            await pilot.pause()
    asyncio.run(go())
    return got, listed


def test_the_home_screen_lists_services_while_a_question_is_typed():
    seen()
    got, listed = answer([*"why is che", "down", "enter", "enter"])
    assert "checkout" in listed[-3] and got == [{"q": "why is checkout"}]


def test_enter_sends_what_was_typed_and_not_what_was_listed():
    seen()
    got, listed = answer([*"why is che", "enter"])
    assert "checkout" in listed[-1] and got == [{"q": "why is che"}]


def test_a_typo_is_not_finished_in_grey_as_if_it_were_right():
    seen()
    assert grey(suggest.Box("prod"), "look at inventroy") == "" and grey(suggest.Box("prod"), "look at inven") == "look at inventory"


def test_a_name_that_starts_later_is_found_by_that_part():
    suggest.keep_names("prod", [("shop", "checkout-worker"), ("shop", "networking")], [], whole=True)
    assert [t for t, _ in offered(suggest.Box("prod"), "restart work")] == ["checkout-worker"]


def test_new_names_are_offered_as_soon_as_they_are_seen():
    seen()
    box = suggest.Box("prod")
    assert offered(box, "look at bask") == []
    suggest.keep_names("prod", [("shop", "basket")], [], whole=False)
    assert offered(box, "look at bask")[0][0] == "basket"
