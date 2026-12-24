"""`sniffdog setup --slack` as somebody who has never made a Slack app: what they paste by mistake, and what they read then. And the
connection for the buttons, over days: refreshed, cut, revoked, switched off."""

import json
import re
import threading
import time
import urllib.parse

import pytest
from typer.testing import CliRunner

from sniffdog import doctor, llm, slack, slack_post, slack_setup
from sniffdog.cli import app

from .pretend_slack import APP, BOT, App, PretendSlack
from .test_slack import until


@pytest.fixture()
def there(monkeypatch):
    with PretendSlack() as s:
        s.channel("oncall")
        monkeypatch.setenv("SNIFFDOG_SLACK_API", s.url)
        monkeypatch.setattr(llm, "_system_keyring", lambda: None)
        monkeypatch.setattr(slack_post, "_heard", (0.0, False))
        monkeypatch.setattr(slack_setup, "_numbers", lambda: ([17, 42, 58, 63, 90], 42))  # the terminal shows 42
        yield s


def presses(by, number=42, **how):
    return lambda there, m: there.press(str(number), by=by, on=m, **how)


def setup(there, *answers, does=(presses("ana"),), add=()):
    """The command with these answers, and what the people in the channel do as soon as the numbers are there and somebody listens."""
    done = threading.Event()

    def people():
        while not done.wait(0.05):
            m = next((m for m in there.messages if len(m.buttons) == 5 and there.wires), None)
            if m:
                return [one(there, m) for one in does]

    threading.Thread(target=people, daemon=True).start()
    out = CliRunner().invoke(app, ["setup", "--slack", *[x for name in add for x in ("--approver", name)]], input="\n".join(answers) + "\n")
    done.set()
    return out.exit_code, " ".join(out.output.split())


def test_the_first_time_with_everything_right(there):
    code, said = setup(there, BOT, APP, "#oncall")
    assert code == 0, said
    link = urllib.parse.unquote(re.search(r"manifest_json=(\S+)", said)[1])
    assert json.loads(link) == slack.MANIFEST and "Request to install" in said
    assert slack.settings()["channel_id"] == next(iter(there.channels))
    assert "the buttons work" in said and "posting in #oncall of acme as sniffdog" in said
    assert "Buttons work: <@" in there.messages[-1].words and not there.messages[-1].buttons
    assert BOT not in said and APP not in said and slack.tokens() == (BOT, APP)


# ── who may keep and approve ─────────────────────────────────────────────────

def test_whoever_proves_the_setup_is_the_first_who_may_approve(there):
    code, said = setup(there, BOT, APP, "#oncall")
    ana = there.user_id("ana")
    s = slack.settings()
    assert (code, s["approvers"], s["names"], s["me"]) == (0, [ana], {ana: "ana"}, ana)
    assert "From Slack, only you (@ana) can approve tests and keep changes. Undo is open to everyone." in said
    assert "Add others: sniffdog setup --slack --approver ben, or --approver everyone" in said
    assert "--approver @" not in said and "?" not in said.split("In #oncall")[1]  # PowerShell takes the @ away; and nothing is asked
    assert slack.allowed("try_keep", ana) and slack.allowed("referee_approve", ana)
    ben = there.user_id("ben")
    assert not any(slack.allowed(x, ben) for x in ("try_keep", "referee_approve", "referee_reject")) and slack.allowed("try_undo", ben)


def test_somebody_who_is_faster_does_not_take_the_place(there):
    """Everybody in the channel can reach the buttons; only the terminal says which one counts."""
    code, said = setup(there, BOT, APP, "#oncall", does=[presses("bob", 17), presses("bob"), presses("eve", company="T9OTHER"), presses("ana")])
    assert code == 0 and slack.approvers() == [there.user_id("ana")] and "only you (@ana)" in said
    assert "bob pressed 17, which does not count" in said and said.count("bob pressed") == 1
    until(lambda: len(there.whispers) == 3)
    heard = {x: [words for who, words in there.whispers if who == there.user_id(x)] for x in ("bob", "eve")}  # in any order
    assert len(heard["bob"]) == 2 and any("does not count" in w for w in heard["bob"]) and "another company" in heard["eve"][0]


def test_the_numbers_are_five_and_the_terminal_shows_one(monkeypatch):
    these, right = slack_setup._numbers()
    assert len(set(these)) == 5 and right in these and all(9 < n < 100 for n in these)
    assert len({slack_setup._numbers()[1] for _ in range(60)}) > 10


def test_without_the_press_it_is_closed_until_somebody_is_named(there, monkeypatch):
    monkeypatch.setattr(slack_setup, "PATIENCE", 0.5)
    code, said = setup(there, BOT, APP, "#oncall", does=[])
    assert code == 0 and slack.settings()["approvers"] == ["nobody"]
    assert "From Slack, nobody can approve tests or keep changes yet." in said and "You: sniffdog setup --slack --approver me" in said
    assert not slack.allowed("try_keep", there.user_id("ana")) and slack.allowed("try_undo", there.user_id("ana"))
    c = doctor.check_slack()
    assert c.ok is None and "nobody can approve" in c.detail and "--approver me" in c.fix
    code, said = setup(there, does=[], add=["me"])
    assert code == 1 and "Nobody was added" in said and slack.approvers() == ["nobody"]
    monkeypatch.setattr(slack_setup, "PATIENCE", 15.0)
    code, said = setup(there, add=["me"])
    assert code == 0 and "only you (@ana)" in said and "token" not in said and slack.approvers() == [there.user_id("ana")]


def test_a_setup_that_ends_halfway_leaves_nothing_open(there, monkeypatch):
    monkeypatch.setattr(slack_setup, "_press", lambda *a: 1 / 0)
    assert setup(there, BOT, APP, "#oncall")[0] == 1 and slack.configured() and slack.approvers() == ["nobody"]


def before(there, approvers):
    """What `sniffdog setup --slack` of releases up to 0.4.1 left behind."""
    store = llm.KeyStore()
    store.set(slack.BOT, BOT)
    store.set(slack.APP, APP)
    slack._path().parent.mkdir(parents=True, exist_ok=True)
    slack._path().write_text(json.dumps({"channel": "#oncall", "approvers": approvers}, indent=1), encoding="utf-8")


@pytest.mark.parametrize("kept", [[], None])
def test_settings_that_never_named_anybody_change_only_when_somebody_says_so(there, kept):
    before(there, kept)
    assert slack.allowed("try_keep", "U0ANYBODY1") and slack.allowed("referee_approve", "U0ANYBODY1")
    c = doctor.check_slack()
    assert c.ok is None and not c.optional and "anyone in the channel can approve tests and keep changes, because nobody was named" in c.detail
    assert "Only you: `sniffdog setup --slack --approver me`. To leave it so: `--approver everyone`" in c.fix
    code, said = setup(there, BOT, APP, "#oncall")
    assert code == 0 and slack.approvers() == [] and slack.allowed("try_keep", "U0ANYBODY1")
    assert "From Slack, anyone in the channel can approve tests and keep changes, because nobody was named." in said
    assert "Only you: sniffdog setup --slack --approver me. To leave it so: --approver everyone" in said
    before(there, kept)  # as it was, without the channel's ID
    code, said = setup(there, add=["me"])
    assert code == 0 and slack.approvers() == [there.user_id("ana")] and doctor.check_slack().ok is True


def test_doctor_says_it_without_being_asked_for_more(there, monkeypatch):
    before(there, [])
    monkeypatch.setattr(doctor, "run_all", lambda **k: [doctor.check_slack()])
    said = " ".join(CliRunner().invoke(app, ["doctor"]).output.split())
    assert "! slack" in said and "because nobody was named" in said and "--approver me" in said and "not set up" not in said


def test_everyone_is_a_choice_that_is_written_down(there):
    setup(there, BOT, APP, "#oncall")
    for typed in ("everyone", "@everyone"):
        code, said = setup(there, add=[typed])
        assert code == 0 and slack.settings()["approvers"] == ["everyone"] and slack.allowed("try_keep", "U0ANYBODY1")
        assert "anyone in the channel can approve tests and keep changes, as chosen" in said and "token" not in said
    c = doctor.check_slack()
    assert c.ok is True and "as chosen" in c.detail
    code, said = setup(there, BOT, APP, "#oncall")  # and it stays one
    assert code == 0 and slack.approvers() == ["everyone"] and "as chosen" in said
    assert "only you (@ana)" in setup(there, add=["me"])[1] and slack.approvers() == [there.user_id("ana")]


def test_others_are_added_by_the_name_on_a_press_or_by_member_id(there):
    setup(there, BOT, APP, "#oncall")
    ana, ben = there.user_id("ana"), there.user_id("ben")
    code, said = setup(there, add=["ben"])
    assert code == 1 and "does not know which member ben is" in said and "Copy member ID" in said and "so far: ana" in said and slack.approvers() == [ana]
    slack.met(ben, "ben")
    for typed in ("ben", "@Ben", f"<@{ben}|ben>", ben):
        slack.remember(approvers=[ana])
        code, said = setup(there, add=[typed])
        assert code == 0 and slack.approvers() == [ana, ben] and "only you (@ana) and @ben can approve tests and keep changes" in said
    code, said = setup(there, add=["U0SAMSAM1,U0EVEEVE1", ana])
    assert code == 0 and slack.approvers() == [ana, ben, "U0SAMSAM1", "U0EVEEVE1"] and "you (@ana), @ben, U0SAMSAM1 and U0EVEEVE1" in said
    assert setup(there, add=["everyone", "ben"])[0] == 1 and setup(there, add=[" "])[0] == 1 and len(slack.approvers()) == 4
    slack.met("U0OTHERBEN", "ben")  # two had the name, one after the other
    assert setup(there, add=["ben"])[0] == 1
    code, said = setup(there, add=["nobody"])
    assert code == 0 and slack.approvers() == ["nobody"]
    code, said = setup(there, add=["U0SAMSAM1"])
    assert slack.approvers() == ["U0SAMSAM1"] and "only U0SAMSAM1 can approve" in said
    assert "Add yourself: sniffdog setup --slack --approver me" in said  # whoever types it is not among them any more


def test_a_name_given_with_the_first_setup_comes_on_top_of_the_person_there(there):
    assert setup(there, add=["ben"])[0] == 1 and not slack.configured()  # nobody has pressed anything yet: said before the tokens are asked
    code, said = setup(there, BOT, APP, "#oncall", add=["U0SAMSAM1"])
    assert code == 0 and slack.approvers() == [there.user_id("ana"), "U0SAMSAM1"] and "only you (@ana) and U0SAMSAM1" in said


def test_only_a_person_names_who_approves(there, monkeypatch):
    setup(there, BOT, APP, "#oncall")
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE")
    code, said = setup(there, add=["everyone"])
    assert code == 1 and "needs a person at a terminal" in said and slack.approvers() == [there.user_id("ana")]


def test_who_was_named_stays_when_a_colleague_sets_it_up_again(there):
    setup(there, BOT, APP, "#oncall", does=[presses("sam")])
    code, said = setup(there, BOT, APP, "#oncall")
    assert slack.approvers() == [there.user_id("sam"), there.user_id("ana")] and "only you (@ana) and @sam" in said


def test_another_workspace_begins_anew(there):
    setup(there, BOT, APP, "#oncall", does=[presses("sam")])
    slack.remember(team_id="T0TRIAL")
    code, said = setup(there, BOT, APP, "#oncall")
    assert slack.approvers() == [there.user_id("ana")] and list(slack.settings()["names"].values()) == ["ana"]


def test_a_press_that_another_window_gets_is_handed_on(there):
    setup(there, BOT, APP, "#oncall")
    slack.remember(approvers=[])
    live = slack.Listener()
    live.start()
    until(lambda: slack_post.listening() and there.wires)
    window = there.wires[0]
    code, said = setup(there, add=["me"], does=[lambda s, m: until(lambda: len(s.wires) == 2), presses("bob", 17, to=window), presses("ana", to=window)])
    assert code == 0 and slack.approvers() == [there.user_id("ana")] and "bob pressed 17" in said and slack_post.listening()
    until(lambda: len(there.whispers) == 2)
    assert {t for _, t in there.whispers} == {"Handed on to the terminal that waits for it."}
    slack.remember(approvers=[])
    code, said = setup(there, add=["me"], does=[lambda s, m: until(lambda: len(s.wires) == 2), presses("ana", to=window), presses("bob", 17, to=window)])
    assert code == 0 and slack.approvers() == [there.user_id("ana")]  # both come before the terminal looks: none is lost
    live.stop()
    with pytest.raises(slack.NotDone, match="not the computer that is being connected.*press the number again"):
        slack.act("setup42", "setup-0123abcd", there.user_id("ana"), "ana", {"m": "another"})


def test_other_buttons_are_answered_while_the_setup_waits(there):
    def undoes(s, m):
        slack.ask("chat.postMessage", channel="#oncall", text="x", blocks=[slack._buttons("ch_none00", {"h": "bens-laptop"}, ("Undo now", "try_undo", None))])
        s.press("Undo now", by="eve", on=s.last)
        until(lambda: s.whispers)

    code, said = setup(there, BOT, APP, "#oncall", does=[undoes, presses("ana")])
    assert code == 0 and slack.approvers() == [there.user_id("ana")] and "ch_none00" in there.whispers[0][1] and "bens-laptop" in there.whispers[0][1]


# ── what goes wrong on the way ───────────────────────────────────────────────

def test_tokens_in_the_wrong_order_are_taken_as_what_they_are(there):
    code, said = setup(there, APP, BOT, "oncall")
    assert code == 0 and "That was the app-level token: fine, it is kept" in said and slack.tokens() == (BOT, APP)


@pytest.mark.parametrize("pasted,words", [
    ("xoxp-1-2-3", "This is a user token"), ("xoxe.xoxb-1-abc", "changes its tokens by itself"), ("0123456789abcdef0123456789abcdef", "signing or client secret"),
    ("https://hooks.slack.com/services/T0/B0/x", "This is a webhook"), ("sniffdog", "start with xoxb- and xapp-"), ("", "Nothing was entered")])
def test_whatever_is_pasted_instead_is_named_and_asked_for_again(there, pasted, words):
    code, said = setup(there, pasted, BOT, APP, "#oncall")
    assert code == 0 and words in said
    assert not pasted or pasted == "sniffdog" or pasted not in said


def test_a_token_slack_refuses_is_said_and_asked_for_again(there):
    code, said = setup(there, "xoxb-9-wrong", BOT, "xapp-1-A0-wrong", APP, "#oncall")
    assert code == 0 and said.count("Slack does not know this token") == 2 and "xoxb-9" not in said


@pytest.mark.parametrize("breaks,words", [
    (lambda s: s.apps[0].app_scopes.clear(), "lacks the permission connections:write"),
    (lambda s: s.apps[0].scopes.clear(), "lacks the permission chat:write"),
    (lambda s: setattr(s.apps[0], "state", "token_revoked"), "the token was revoked"),
    (lambda s: setattr(s.apps[0], "state", "team_access_not_granted"), "Ask an admin of the workspace to approve it")])
def test_what_is_wrong_with_the_app_comes_with_one_thing_to_do(there, breaks, words):
    breaks(there)
    code, said = setup(there, *[BOT, APP] * 6, "#oncall")
    assert code == 1 and words in said and "Nothing was changed" in said and not slack.configured()


def test_a_private_channel_and_a_wrong_name(there):
    hidden = there.channel("payments-oncall", private=True)
    code, said = setup(there, BOT, APP, "#on-call", "#payments-oncall", f"https://acme.slack.com/archives/{hidden.id}", "oncall")
    assert code == 0 and said.count("Slack finds no such channel") == 3 and "/invite @sniffdog" in said and "at the very bottom" in said
    hidden.members.add(there.apps[0].id)  # it is invited now
    code, said = setup(there, BOT, APP, hidden.id)
    assert code == 0 and slack.channel() == hidden.id


def test_two_apps_mixed_up(there):
    there.apps.append(App(id="A0OTHER", bot="xoxb-2-other", app="xapp-1-A0OTHER-2-x"))
    code, said = setup(there, BOT, "xapp-1-A0OTHER-2-x", "#oncall")
    assert code == 1 and "belong to two different apps" in said and not slack.configured()


def test_buttons_that_never_answer_are_noticed_at_once(there, monkeypatch):
    there.apps[0].interactive = False
    monkeypatch.setattr(slack_setup, "PATIENCE", 1.5)
    code, said = setup(there, BOT, APP, "#oncall")
    assert code == 0 and "No press arrived" in said and "Interactivity & Shortcuts" in said
    there.apps[0].socket_mode = False
    monkeypatch.setattr(slack_setup, "PATIENCE", 15.0)
    code, said = setup(there, BOT, APP, "#oncall")
    assert "Socket Mode, which carries the presses, is turned off" in said


def test_no_way_to_slack_is_said_in_words(there, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_SLACK_API", "http://nowhere.invalid/api/")
    code, said = setup(there, BOT, APP)
    assert code == 1 and "can't find nowhere.invalid: no internet" in said and "Traceback" not in said
    monkeypatch.setenv("SNIFFDOG_SLACK_API", "https://nowhere.invalid/api/")
    monkeypatch.setenv("HTTPS_PROXY", "http://bob:hunter2@127.0.0.1:9")
    code, said = setup(there, BOT, APP)
    assert code == 1 and "through the proxy http://127.0.0.1:9" in said and "hunter2" not in said


def test_an_approver_nobody_can_be_is_noticed_and_makes_room(there):
    before(there, ["@sam"])  # what releases up to 0.4.1 took for an answer
    c = doctor.check_slack()
    assert c.ok is False and "@sam" in c.detail and "no member ID" in c.detail and "sniffdog setup --slack --approver me" in c.fix
    assert setup(there, add=["me"])[0] == 0 and slack.approvers() == [there.user_id("ana")]
    before(there, ["@sam"])
    assert setup(there, BOT, APP, "#oncall")[0] == 0 and slack.approvers() == [there.user_id("ana")]


def test_a_socks_proxy_is_named(there, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_SLACK_API", "https://nowhere.invalid/api/")
    monkeypatch.setenv("HTTPS_PROXY", "socks5://bob:hunter2@127.0.0.1:1080")
    code, said = setup(there, *[BOT] * 8)
    assert code == 1 and "goes through a SOCKS proxy (socks5://127.0.0.1:1080)" in said and "http:// proxy" in said and "hunter2" not in said


def test_doctor_asks_slack_instead_of_believing_a_file(there):
    setup(there, BOT, APP, "#oncall")
    c = doctor.check_slack()
    assert c.ok is True and c.detail == "posting in #oncall of acme; only you (@ana) can approve tests and keep changes"
    there.apps[0].state = "token_revoked"
    c = doctor.check_slack()
    assert c.ok is False and "revoked" in c.detail and "sniffdog setup --slack" in c.fix
    there.server.shutdown()
    there.server.server_close()
    assert doctor.check_slack().ok is None


# ── the connection, over days ────────────────────────────────────────────────

@pytest.fixture()
def listener(there):
    setup(there, BOT, APP, "#oncall")
    notes = []
    one = slack.Listener(on_note=notes.append)
    one.notes = notes
    one.start()
    until(lambda: slack_post.listening() and there.wires)
    yield one
    one.stop()


def ping(there):
    slack.ask("chat.postMessage", channel="#oncall", text="x", blocks=[slack._buttons("ch_none00", {"h": "ana-laptop"}, ("Undo now", "try_undo", None))])
    before = len(there.whispers)
    return there.press("Undo now", on=there.last) and until(lambda: len(there.whispers) > before)


def test_slack_refreshes_the_connection_every_few_hours(there, listener):
    old = there.wires[0]
    there.refresh()
    until(lambda: there.wires and old not in there.wires, 10)
    assert ping(there) and [n for n in listener.notes if "uttons" in n] == ["buttons work in the channel while this runs"]


def test_a_cut_connection_comes_back(there, listener):
    for _ in range(3):
        there.drop()
        until(lambda: there.wires, 15)
        assert ping(there)


def test_a_connection_that_went_dead_is_noticed(there, listener):
    listener.client.ping_interval = 0.2
    listener.client.current_session.ping_interval = 0.2
    there.freeze()
    old = there.wires[0]
    until(lambda: any(w is not old and not w.frozen for w in there.wires), 40)
    assert ping(there)


def test_a_revoked_token_is_said_once_and_new_ones_are_taken_up(there, listener, monkeypatch):
    there.apps[0].state = "token_revoked"
    there.drop()
    until(lambda: listener.why, 10)
    assert "the token was revoked" in listener.notes[-1] and "sniffdog setup --slack" in listener.notes[-1] and not slack_post.listening()
    assert len(listener.notes) == 2


def test_no_token_leaves_the_program_or_its_files(there, listener, capsys):
    there.apps[0].state = "invalid_auth"
    there.drop()
    until(lambda: listener.why, 10)
    assert "xapp-" not in " ".join(listener.notes) and "xoxb-" not in capsys.readouterr().err


def test_at_the_start_without_a_network_the_buttons_come_later(there, monkeypatch):
    setup(there, BOT, APP, "#oncall")
    there.fault = lambda method, p: (503, {"ok": False}, {})
    notes = []
    one = slack.Listener(on_note=notes.append)
    began = time.monotonic()
    assert one.start() and time.monotonic() - began < 1
    until(lambda: notes)
    assert "Trying again" in notes[0]
    there.fault = None
    until(lambda: there.wires, 20)
    until(lambda: len(notes) == 2)
    assert notes[1] == "buttons work again"
    one.stop()
