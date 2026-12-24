"""The first minutes of somebody who has nothing set up yet."""

import io

import pytest

from sniffdog import connect, connect_cli, demo, hello, kit
from sniffdog.ui import make_console


@pytest.fixture()
def con(monkeypatch):
    out = io.StringIO()
    c = make_console(file=out, width=100)
    monkeypatch.setattr(kit, "console", lambda: c)
    c.said = out.getvalue
    return c


def test_the_recording_shows_the_cause_the_proof_and_what_was_caught(con):
    demo.play(con)
    said = con.said()
    assert "shop/checkout" in said and "69.5% lower" in said and "higher" not in said and "Made things worse" in said and "Not proven" in said
    assert "recording" in said and "sniffdog connect" in said
    assert "referee promote" not in said  # no command that would not work here


def test_it_can_be_left_after_any_part(con):
    demo.play(con, lambda: False)
    assert "What broke" in con.said() and "69.5%" not in con.said()


def test_without_a_cluster_the_first_run_offers_the_recording_and_asks_for_no_key(con, monkeypatch):
    asked = []
    monkeypatch.setattr(connect, "ran_before", lambda: False)
    monkeypatch.setattr(connect, "discover", lambda cloud=True: connect.Found())
    monkeypatch.setattr(connect_cli, "choose_model", lambda *a: asked.append("model") or "")
    monkeypatch.setattr(hello, "look", lambda con: None)
    hello.run(read=lambda text: "")
    said = con.said()
    assert not asked and "recording" in said and "69.5%" in said


def test_and_no_is_an_answer(con, monkeypatch):
    monkeypatch.setattr(connect, "ran_before", lambda: False)
    monkeypatch.setattr(connect, "discover", lambda cloud=True: connect.Found())
    monkeypatch.setattr(hello, "look", lambda con: None)
    hello.run(read=lambda text: "q")
    assert "69.5%" not in con.said() and "sniffdog connect" in con.said()


def test_a_cluster_that_does_not_answer_is_not_met_with_a_recording(con, monkeypatch):
    monkeypatch.setattr(connect, "ran_before", lambda: False)
    monkeypatch.setattr(connect, "discover", lambda cloud=True: connect.Found(clusters=[connect.Cluster(context="prod", file="x")]))
    for step in ("choose_cluster", "choose_model", "choose_metrics", "choose_team"):
        monkeypatch.setattr(connect_cli, step, lambda *a: "")
    monkeypatch.setattr(hello, "look", lambda con: None)
    hello.run(read=lambda text: "q")
    assert "69.5%" not in con.said() and "try again" in con.said()


def test_nobody_at_the_keyboard_is_told_how_instead_of_being_waited_for(con, monkeypatch):
    from sniffdog import cli, setup_cli

    monkeypatch.setattr(cli, "_can_prompt", lambda: False)
    monkeypatch.setattr(cli, "_msys_terminal", lambda stream: False)
    monkeypatch.setattr(connect_cli, "pick", lambda message, options, default=None: ("key", None, None))
    monkeypatch.setattr(setup_cli, "guided", lambda *a: pytest.fail("it waits for a key nobody can type"))
    assert connect_cli.choose_model(con, connect.Found(), True) == ""
    assert "--key-stdin" in con.said()


# ── joining a team ───────────────────────────────────────────────────────────

INVITE = "sdi_" + "a" * 60
ADDON = """
from sniffdog import __version__
def join(invite, welcome=True):
    print("joined with", invite)
"""


def join_with(monkeypatch, tmp_path, install, *args):
    import sys

    import typer
    from typer.testing import CliRunner

    from sniffdog import addon_install, addons

    monkeypatch.setattr(addons, "addons_root", lambda: tmp_path / "addons")
    monkeypatch.setattr(addons, "_loaded", [None])
    monkeypatch.setattr(addon_install, "install", install)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "sniffdog_team", raising=False)
    app = typer.Typer()
    addons.register(app)
    out = CliRunner().invoke(app, ["login", *args])
    sys.modules.pop("sniffdog_team", None)
    return out


def test_the_invite_is_all_a_new_teammate_needs(monkeypatch, tmp_path):
    from sniffdog import __version__

    def install():
        (tmp_path / "addons" / __version__ / "sniffdog_team").mkdir(parents=True)
        (tmp_path / "addons" / __version__ / "sniffdog_team" / "__init__.py").write_text(ADDON, encoding="utf-8")

    out = join_with(monkeypatch, tmp_path, install, INVITE)
    assert out.exit_code == 0 and "installing Sniffdog Team" in out.output and "joined with sdi_" in out.output


def test_an_install_that_fails_says_that_the_invite_still_works(monkeypatch, tmp_path):
    from sniffdog.backends import CLIError

    def install():
        raise CLIError("cannot reach GitHub")

    out = join_with(monkeypatch, tmp_path, install, INVITE)
    assert out.exit_code == 1 and "cannot reach GitHub" in out.output and "was not used" in out.output


@pytest.mark.parametrize("args,says", [((), "paste the invite"), (("sdi_x",), "not a whole invite"), (("hello",), "not a whole invite")])
def test_login_without_a_whole_invite_installs_nothing(monkeypatch, tmp_path, args, says):
    out = join_with(monkeypatch, tmp_path, lambda: pytest.fail("installed for nothing"), *args)
    assert out.exit_code == 2 and says in out.output


@pytest.mark.parametrize("error,says", [
    ("aws: [ERROR]: An error occurred (NoRegion): You must specify a region. You can also configure your region by running "
     "\"aws configure\".", "no region is set"),
    ("aws: [ERROR]: " + "a very long explanation " * 20, "…"),
])
def test_what_a_cloud_cli_says_is_never_cut_in_the_middle_of_a_word(error, says):
    note = connect.cloud_note("AWS", Exception(error), "`aws sso login`")
    assert says in note and len(note) < 220 and "running \"aw" not in note and not note.endswith("explanat…)")
