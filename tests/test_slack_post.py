"""What arrives in the channel, and what happens to it when Slack is busy, away, or refuses it; tests that wait for a person; and
several computers of a team on one app."""

import re
import time
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from backend.harness import undo as U
from backend.harness.referee import RefereeStore
from sniffdog import ask_person, backends, slack, slack_post, try_cli
from sniffdog.cli import app

from .pretend_slack import BOT, App
from .test_slack import elsewhere, shown, team, tls, until  # noqa: F401 - fixtures

@pytest.fixture()
def agent(team, monkeypatch):  # noqa: F811
    """An agent that proposes fixes for a workload that runs out of memory. Its test is over when the test here says so."""
    monkeypatch.setenv("SNIFFDOG_USER", "ana")
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    team.cluster.workload("shop", "payments", dies="OOMKilled")
    backend = backends.LocalBackend()
    backend.ensure_agent("bits")

    def submit(change=None):
        got = backend.referee_submit({"workload": {"namespace": "shop", "deployment": "payments"}, "change": [{"container": "app", **(change or {
            "resources": {"limits": {"memory": "512Mi"}}})}], "claim": {"metric": "health", "direction": "up", "min_effect_pct": 50}}, "bits")
        assert got["status"] == "awaiting_approval", got
        return got["submission_id"]

    started = []

    def spawn(sid, by=""):
        started.append((sid, by))
        RefereeStore(backend.memory).update(sid, status="running")
        return SimpleNamespace(poll=lambda: None), True

    def finish(sid, status):
        RefereeStore(backend.memory).update(sid, status=status)
        slack_post.verdict(sid, backend.referee_view(sid))

    monkeypatch.setattr(ask_person, "SPAWN", spawn)
    team.submit, team.started, team.finish, team.backend = submit, started, finish, backend
    return team


# ── a test that waits for a person ───────────────────────────────────────────

def test_a_test_is_approved_for_exactly_what_the_message_shows(agent):
    agent.listen()
    sid = agent.submit()
    m = agent.said("a test waits for a person")
    assert "*shop/payments*" in m.words and "512Mi" in m.words and "proposed by bits" in m.words
    assert "It is tested on a copy next to an unchanged copy" in m.words and "The deployment itself is not changed" in m.words
    assert [b["text"]["text"] for b in m.buttons] == ["Approve test", "Reject"]
    agent.slack.press("Approve test", by="ana", on=m)
    until(lambda: agent.started)
    assert agent.started == [(sid, "ana in Slack")]
    until(lambda: "the test is running, approved by <@" in m.words and not m.buttons)
    agent.finish(sid, "confirmed")
    v = agent.said("is over")
    assert f"<@{agent.slack.user_id('ana')}> the test of `{sid}` is over: *proven*" in v.words and f"sniffdog referee promote {sid}" in v.words
    until(lambda: "*shop/payments*: proven" in m.words)
    assert len(agent.slack.messages) == 2


def test_who_may_approve_stands_in_the_message_and_nobody_else_starts_a_test(agent):
    ana = agent.slack.user_id("ana")
    slack.save_settings("#oncall", [ana], names={ana: "ana"})
    agent.listen()
    sid = agent.submit()
    m = agent.said("a test waits for a person")
    assert "Approve and reject: ana" in m.words
    for button in ("Approve test", "Reject"):
        before = len(agent.slack.whispers)
        agent.slack.press(button, by="eve", on=m)
        assert f"Only <@{ana}> can approve and reject tests from Slack. Nothing was done." in until(lambda: agent.slack.whispers[before:])[0][1]
    assert agent.backend.referee_view(sid)["outcome"] == "awaiting_approval" and len(m.buttons) == 2
    slack.save_settings("#oncall", ["everyone"])
    shown(lambda: "Approve and reject: anyone here" in m.words)
    slack.save_settings("#oncall", ["nobody"])
    shown(lambda: not m.buttons and f"`sniffdog referee approve {sid}`" in m.words)


def test_a_test_that_waits_is_in_the_brief_and_is_rejected_there(agent):
    agent.listen()
    sid = agent.submit()
    agent.said("a test waits for a person")
    out = CliRunner().invoke(app, ["brief", "--slack", "app"])
    assert out.exit_code == 0 and "posted to Slack" in out.output, out.output
    brief = agent.slack.last
    assert "a test waits for a person" in brief.words and "Approve test" in [b["text"]["text"] for b in brief.buttons]
    assert sid in CliRunner().invoke(app, ["brief", "--handover"]).output
    agent.slack.press("Reject", by="ana", on=brief)
    until(lambda: all("rejected by <@" in m.words and not m.buttons for m in agent.slack.messages[:2]))
    assert not agent.started


def test_a_brief_goes_on_when_one_of_its_things_was_decided_on_another_computer(agent):
    agent.listen()
    ref, sid = agent.change(), agent.submit()
    assert CliRunner().invoke(app, ["brief", "--slack", "app"]).exit_code == 0
    brief = agent.said("Undone at", [m for m in agent.slack.messages if "a test waits" in m.words])
    try_cli._finish(U.load(ref), U.KEPT, "kept by ana in Slack")  # what the window here writes once it has read that in the cluster
    shown(lambda: "*Kept* by ana at" in brief.words)
    agent.backend.referee_reject(sid, "rejected by ben", by="ben")
    shown(lambda: "*shop/payments*: rejected" in brief.words and not brief.buttons)
    assert "*Kept* by ana at" in brief.words


@pytest.mark.parametrize("change", [{"env": {"UPSTREAM": "x" * 500}}, {"env": {f"SETTING_{i}": "on" for i in range(30)}}])
def test_what_a_channel_can_not_show_whole_is_not_approved_there(agent, change):
    agent.listen()
    sid = agent.submit(change)
    m = agent.said("a test waits for a person")
    assert "too long" in m.words and len(m.words) < 600
    assert [b["text"]["text"] for b in m.buttons] == ["Reject"] and f"sniffdog referee approve {sid}" in m.words
    with pytest.raises(slack.NotDone, match="does not show the whole change"):
        slack.act("referee_approve", sid, "U1", "ana")
    assert not agent.started


def test_a_value_that_stays_hidden_is_not_approved_unseen():
    contract = {"actions": [{"kind": "patch_container", "target": "a", "namespace": "b", "container_patch": {
        "container": "app", "env": {"UPSTREAM": "https://bob:hunter2hunter2@api/x"}}}]}
    lines, mark = slack.shown_change(contract)
    assert not lines and mark


def test_a_change_to_production_itself_has_no_approve_button(agent):
    agent.listen()
    sid = agent.submit()
    m = agent.said("a test waits for a person")
    view = agent.backend.referee_view(sid)
    backends.LocalBackend.referee_view, real = (lambda self, s: {**view, "on_copy": False}), backends.LocalBackend.referee_view
    try:
        slack_post.refresh(sid)
        assert "changes production itself" in m.words and [x["text"]["text"] for x in m.buttons] == ["Reject"]
        with pytest.raises(slack.NotDone, match="changes production itself"):
            slack.act("referee_approve", sid, "U1", "ana")
    finally:
        backends.LocalBackend.referee_view = real


def test_a_fix_for_another_cluster_is_not_started_here(agent, monkeypatch):
    agent.listen()
    agent.submit()
    m = agent.said("a test waits for a person")
    monkeypatch.setattr(backends.LocalBackend, "wrong_cluster", lambda self, s: "this fix was proposed for the cluster prod")
    agent.slack.press("Approve test", by="ana", on=m)
    assert "proposed for the cluster prod" in until(lambda: agent.slack.whispers and agent.slack.whispers[-1][1])
    assert not agent.started and len(m.buttons) == 2


# ── Slack is busy, away, or refuses ──────────────────────────────────────────

def test_what_slack_does_not_take_is_sent_later_as_things_are_then(team):  # noqa: F811
    team.slack.fault = lambda method, p: "cut-before" and (503, {"ok": False, "error": "service_unavailable"}, {})
    ref = team.change()
    until(lambda: slack_post.waiting() and slack_post.waiting()[0]["state"] == "waiting")
    assert not team.slack.messages
    team.slack.fault = None
    assert CliRunner().invoke(app, ["try", "undo", ref]).exit_code == 0
    slack_post.try_again_now()
    slack_post.deliver(patience=2)
    m = team.said("Undone")
    assert not m.buttons and "unless somebody keeps it" not in m.words and len(team.slack.messages) == 1 and not slack_post.waiting()


def test_a_lost_answer_does_not_put_the_message_there_twice(team):  # noqa: F811
    real, lost = team.slack.call, []

    def call(method, token, p):
        said = real(method, token, p)
        if method == "chat.postMessage" and not lost:
            lost.append(1)
            raise ConnectionError  # it is in the channel, and nobody hears so
        return said

    team.slack.call = call
    team.change()
    until(lambda: slack_post.waiting() and slack_post.waiting()[0]["state"] == "waiting")
    assert len(team.slack.messages) == 1
    slack_post.try_again_now()
    slack_post.deliver(patience=2)
    assert len(team.slack.messages) == 1 and not slack_post.waiting()


def test_slacks_wish_to_wait_is_kept_by_every_command(team):  # noqa: F811
    team.slack.fault = lambda method, p: (429, {"ok": False, "error": "ratelimited"}, {"Retry-After": "2"})
    assert slack_post.now("plain", {"text": "one", "blocks": []}, patience=0)[0] == "kept"
    asked = len(team.slack.calls)
    assert slack_post.now("plain", {"text": "two", "blocks": []}, patience=0)[0] == "kept"
    assert len(team.slack.calls) == asked  # it was not asked again before the time it named
    team.slack.fault = None
    assert slack_post.now("plain", {"text": "three", "blocks": []}, patience=6) == ("sent", "")
    assert [m.text for m in team.slack.messages] == ["one", "two", "three"]


def test_a_burst_of_messages_arrives_whole_and_in_order(team):  # noqa: F811
    team.slack.burst = 3
    for i in range(6):
        slack_post._add("plain", "", {"text": f"message {i}", "blocks": []})
    slack_post.deliver(patience=12)
    assert [m.text for m in team.slack.messages] == [f"message {i}" for i in range(6)]


def test_a_message_whose_form_is_refused_arrives_as_text(team):  # noqa: F811
    assert slack_post.now("plain", {"text": "short", "blocks": [slack._section("what it says"), {"type": "video"}]}) == ("sent", "")
    assert team.slack.last.text == "what it says" and not team.slack.last.blocks


@pytest.mark.parametrize("error,words", [
    ("token_revoked", "the token was revoked"), ("account_inactive", "no longer installed"), ("channel_not_found", "/invite @sniffdog"),
    ("is_archived", "archived"), ("restricted_action_read_only_channel", "a rule of the workspace"), ("token_expired", "token rotation"),
    ("team_access_not_granted", "admin of the workspace")])
def test_what_needs_a_person_is_said_once_with_what_to_do(team, error, words):  # noqa: F811
    team.slack.fault = lambda method, p: (200, {"ok": False, "error": error}, {})
    out = CliRunner().invoke(app, ["brief", "--slack", "app"])
    said = " ".join(out.output.split())
    assert out.exit_code == 1 and words in said and error not in said and BOT not in said, said


def test_a_brief_that_slack_does_not_take_now_is_no_error(team):  # noqa: F811
    team.slack.server.shutdown()
    team.slack.server.server_close()
    out = CliRunner().invoke(app, ["brief", "--slack", "app"])
    assert out.exit_code == 0 and "kept and sent" in " ".join(out.output.split()), out.output


# ── short, whole and safe ────────────────────────────────────────────────────

def test_no_name_and_no_number_of_things_breaks_a_message(team):  # noqa: F811
    from sniffdog import brief_cli

    long = "a-" * 120 + "&<@U1>`*_"
    c = {"still_dying": True, "ref": f"shop/{long}", "headline": "died 400 times: " + "&" * 900, "next_step": "sniffdog why " + "<x>" * 200,
         "change": {"words": ["image " + "&" * 500] * 9}, "last_words": ["password=hunter2 <!channel> " + "&" * 900] * 9, "last": time.time()}
    f = {"severity": "broken", "title": long, "cause": "&" * 4000, "next_step": "x" * 4000}
    b = {"casualties": [c] * 40, "heading": [{"ref": long, "next_step": "raise it", "kind": "memory", "eta": time.time()}] * 40, "still_dying": 40,
         "also_noticed": ["<!here> " + "n" * 400] * 40, "cluster": {"findings": [f] * 40}, "window": {"words": "Last 24 hours", "seconds": 86400},
         "totals": {"workloads": 40, "restarts": 9}, "savings": None}
    brief_cli.heading_line, real = (lambda h, now: "memory is full in 2 hours"), brief_cli.heading_line
    try:
        data = slack_post.brief(b, [], "prod", time.time(), with_logs=True)
    finally:
        brief_cli.heading_line = real
    assert slack_post.now("brief", data) == ("sent", "")
    m = team.slack.last
    assert m.blocks and len(m.blocks) <= 24 and len(m.words.replace("&amp;", "&")) < 9000 and "35 more that died" in m.words
    assert "hunter2" not in m.words and "<!channel>" not in m.words and "<!here>" not in m.words and "<@U1>" not in m.words
    assert not re.search(r"&(?!amp;|lt;|gt;)", m.words)  # nothing was cut through the middle of an escaped sign


def test_log_lines_go_there_only_when_somebody_asked_for_them(team):  # noqa: F811
    d = {"namespace": "shop", "workload": "checkout", "pod": "checkout-1", "container": "app", "reason": "Error", "exit_code": 1,
         "finished": time.time(), "logs": ["one", "the last words"]}
    for with_logs, there in ((False, False), (True, True)):
        c = slack_post.Courier("prod", "ca:1", with_logs=with_logs)
        c.died(d)
        c._fold([c.q.get()])
        slack_post.deliver()
        assert ("the last words" in team.slack.last.words) is there
        slack_post._change(slack_post._rows("kind='deaths'")[-1]["n"], state="closed")
    assert "its last 2 log lines are kept" in team.slack.messages[-2].words


def test_a_long_handover_says_that_it_was_cut(team):  # noqa: F811
    blocks = slack_post.markdown("# Handover\n" + "- **shop/checkout** died, password=hunter2 <!channel>\n" * 400, "sniffdog brief --handover")
    assert slack_post.now("plain", {"text": "Handover", "blocks": blocks}) == ("sent", "")
    assert "more lines. All of it: `sniffdog brief --handover`" in team.slack.last.words
    assert "hunter2" not in team.slack.last.words and "<!channel>" not in team.slack.last.words


def test_no_token_is_ever_written_anywhere_but_where_keys_are_kept(team):  # noqa: F811
    team.slack.apps[0].state = "token_revoked"
    team.change()
    until(lambda: slack_post.waiting() and slack_post.waiting()[0]["why"])
    for file in team.home.rglob("*"):
        if file.is_file() and file.name != "llm-keys.json":
            assert b"xoxb-" not in file.read_bytes() and b"xapp-" not in file.read_bytes(), file


# ── deaths ───────────────────────────────────────────────────────────────────

def die(c, workload="checkout", reason="OOMKilled", at=None):
    c.died({"namespace": "shop", "workload": workload, "pod": f"{workload}-1", "container": "app", "alone": True, "reason": reason, "exit_code": 137,
            "finished": at or time.time(), "logs": []})


def run(c, times=1):
    """As the thread would, without its pauses."""
    for _ in range(times):
        c.TOGETHER = 0
        c.next_look = 0
        with slack_post._db() as con:
            con.execute("UPDATE said SET after=0")
        c.turn()


def test_a_crash_loop_is_one_message_that_counts(team):  # noqa: F811
    c = slack_post.Courier("prod", "ca:1")
    for i in range(300):
        die(c, at=time.time() - 300 + i)
        if i % 60 == 0:
            run(c)
    run(c, 2)
    assert len(team.slack.messages) == 1 and "*shop/checkout* OOMKilled, 300 times since" in team.slack.last.words
    assert slack_post.Courier("prod", "ca:1").watch.cluster == c.watch.cluster  # after a restart it is the same cluster
    again = slack_post.Courier("prod", "ca:1")
    again.watch.speaks, again.watch.next = True, time.monotonic() + 99
    die(again)
    run(again, 2)
    assert len(team.slack.messages) == 1 and "301 times" in team.slack.last.words


def test_a_node_that_takes_forty_workloads_with_it_is_one_list(team):  # noqa: F811
    c = slack_post.Courier("prod", "ca:1")
    for i in range(40):
        die(c, f"service-{i}", "Error")
    run(c, 2)
    for i in range(40, 45):
        die(c, f"service-{i}", "Error")
    run(c, 2)
    assert len(team.slack.messages) == 1
    assert "45 workloads had deaths" in team.slack.last.words and "and 35 more" in team.slack.last.words


# ── two computers, one channel ───────────────────────────────────────────────

@pytest.fixture()
def two(team, monkeypatch, tmp_path):  # noqa: F811
    """`brief --live` on ana's and on sam's computer, for the same cluster."""
    first = slack_post.Courier("prod", "ca:1", on_note=lambda m: notes.append(("ana", m)))
    second = slack_post.Courier("prod", "ca:1", on_note=lambda m: notes.append(("sam", m)))
    notes, homes = [], {id(first): backends.HOME}
    homes[id(second)] = elsewhere(team, monkeypatch, tmp_path)

    def at(c, times=1):
        monkeypatch.setattr(backends, "HOME", homes[id(c)])
        run(c, times)

    team.first, team.second, team.at, team.notes = first, second, at, notes
    return team


def test_only_one_of_two_computers_tells_the_channel(two):
    two.at(two.first)
    two.at(two.second)
    assert (two.first.watch.speaks, two.second.watch.speaks) == (True, False) and len(two.slack.scheduled) == 1
    for _ in range(3):
        for c in (two.first, two.second):
            die(c)
        two.at(two.first)
        two.at(two.second)
    assert len(two.slack.messages) == 1 and "3 times" in two.slack.last.words
    assert any("watches this cluster too" in m for who, m in two.notes if who == "sam")


def test_the_other_one_takes_over_when_the_first_is_closed_or_silent(two):
    two.at(two.first)
    two.at(two.second)
    two.first.stop(patience=1)  # Ctrl-C on ana's computer
    assert not two.slack.scheduled and not two.slack.messages
    die(two.second, "cart")
    two.second.watch.next = 0
    two.at(two.second, 2)
    assert two.second.watch.speaks and "shop/cart" in two.slack.last.words and len(two.slack.messages) == 1
    # now sam's laptop is shut without a word, and ana starts again
    third = slack_post.Courier("prod", "ca:1")
    run(third)
    assert third.watch.speaks is False
    two.slack.ahead = 460.0
    slack.slack_time()
    third.watch.next = 0
    run(third, 2)
    third.watch.next = 0
    run(third, 2)
    assert third.watch.speaks and len(two.slack.scheduled) == 1 and not two.slack.post_what_is_due(two.slack.now() + 60)


def test_when_nobody_watches_any_more_slack_says_so_itself(two):
    two.at(two.first)
    two.slack.ahead = 905.0
    posted = two.slack.post_what_is_due()
    assert len(posted) == 1 and "Nobody is watching prod any more" in posted[0].words and "sniffdog brief --live" in posted[0].words
    two.first.watch.next = 0
    two.at(two.first, 2)  # it wakes up: one notice again, and it still speaks
    assert two.first.watch.speaks and len(two.slack.scheduled) == 1


def test_two_that_begin_at_once_agree_on_one(two):
    real = two.first.watch._list
    two.first.watch._list = lambda: [r for r in real() if False]  # it looks before the other one's notice is there
    a = two.first
    a.watch.turn()
    a.watch._list = real
    two.second.watch.turn()
    two.at(two.second)
    assert [a.watch.speaks, two.second.watch.speaks].count(True) == 1 and len(two.slack.scheduled) == 1


def test_two_apps_know_nothing_of_each_other(team):  # noqa: F811
    team.slack.apps.append(App(id="A0OTHER", bot="xoxb-2-other-bot-token", app="xapp-1-A0OTHER-2-x"))
    assert slack.ask("auth.test", token="xoxb-2-other-bot-token")["user_id"] == "U0OTHER"
