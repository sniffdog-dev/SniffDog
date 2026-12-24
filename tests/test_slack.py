"""The channel of a small team, against a pretend Slack over real HTTP and a real WebSocket, and a pretend cluster over real HTTP."""

import json
import os
import socket
import threading
import time
from types import SimpleNamespace as NS

import pytest
from typer.testing import CliRunner

from backend.harness import undo as U
from sniffdog import backends, kit, llm, slack, slack_post, try_cli
from sniffdog.cli import app

from .pretend_days import Watched
from .pretend_slack import APP, BOT, PretendSlack

KUBECTL = """
import json, os, sys, urllib.request
at, (_, _, ns, _, _, dep, pair) = os.environ["PRETEND_AT"], sys.argv
name, value = pair.split("=", 1)
body = {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [{"name": name, "value": value}]}]}}}}
r = urllib.request.Request(f"{at}/apis/apps/v1/namespaces/{ns}/deployments/{dep.split('/')[1]}", json.dumps(body).encode(), method="PATCH",
                           headers={"Content-Type": "application/strategic-merge-patch+json"})
urllib.request.build_opener(urllib.request.ProxyHandler({})).open(r, timeout=5).read(); print("deployment.apps/x env updated")
"""


def until(what, patience=8.0):
    """Wait for something that happens in another thread."""
    end = time.monotonic() + patience
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(0.02)
    raise AssertionError("it did not happen in time")


def shown(what):
    """Wait for a message to say so while it is brought up to date again and again, as the live window does every few seconds: a
    connection that is refused once is no failure."""
    return until(lambda: slack_post.refresh() or what(), 20)


@pytest.fixture()
def team(tmp_path, monkeypatch):
    with PretendSlack() as there, Watched() as cluster:
        cluster.workload("shop", "checkout", env=[{"name": "POOL", "value": "10"}])
        cluster.program("kubectl", KUBECTL)
        monkeypatch.setenv("KUBECONFIG", cluster.kubeconfig)
        monkeypatch.setenv("PRETEND_AT", cluster.url)
        monkeypatch.setenv("PATH", str(cluster.bin) + os.pathsep + os.environ["PATH"])
        monkeypatch.setenv("SNIFFDOG_SLACK_API", there.url)
        monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "memory.sqlite3"))
        monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "checkpoint.sqlite3"))
        monkeypatch.setattr(llm, "_system_keyring", lambda: None)
        monkeypatch.setattr(slack_post, "_heard", (0.0, False))
        kit.forget()
        there.channel("oncall")
        store = llm.KeyStore()
        store.set(slack.BOT, BOT)
        store.set(slack.APP, APP)
        slack.save_settings("#oncall", [])
        on = NS(slack=there, cluster=cluster, home=backends.HOME, listeners=[])

        def listen():
            one = slack.Listener()
            assert one.start()
            until(lambda: slack_post.listening() and there.wires)
            on.listeners.append(one)
            return one

        def change(value="40", *more):
            out = CliRunner().invoke(app, ["try", "--detach", *more, "--", "kubectl", "-n", "shop", "set", "env", "deploy/checkout", f"POOL={value}"])
            assert out.exit_code == 0, out.output
            kept = U.all_records(5)
            assert kept, out.output
            return kept[0]["id"]

        def pool():
            return cluster.get("apps/v1", "deployments", "checkout", "shop")["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"]

        def said(text, among=None):
            return until(lambda: next((m for m in reversed(among or there.messages) if text in m.words), None))

        on.listen, on.change, on.pool, on.said = listen, change, pool, said
        yield on
        for one in on.listeners:
            one.stop()
        until(lambda: not [t for t in threading.enumerate() if t.name == "slack-post"], 20)
        kit.forget()


def test_without_slack_nothing_is_written_and_nothing_is_asked(team):
    (team.home / "slack.json").unlink()
    team.change()
    time.sleep(0.3)
    assert not team.slack.calls and not (team.home / "slack.sqlite3").exists()


def crons(team):
    return [n for _, n in team.cluster.objects.get(("batch/v1", "cronjobs"), {})]


# ── a change, and its two buttons ────────────────────────────────────────────

def test_a_change_is_kept_from_the_channel(team):
    team.listen()
    ref = team.change("forty")
    m = team.said("Undone at")
    assert "*shop/checkout* was changed" in m.words and "POOL" in m.words and "forty" not in m.words  # names of settings, never values
    assert [b["text"]["text"] for b in m.buttons] == ["Keep it", "Undo now"] and "Keep: anyone here · Undo: anyone here" in m.words
    assert crons(team)
    assert team.slack.press("Keep it", by="ana", on=m)
    until(lambda: "Kept" in m.words)
    assert f"<@{team.slack.user_id('ana')}>" in m.words and "<!date^" in m.words and not m.buttons
    assert U.load(ref)["status"] == U.KEPT and U.load(ref)["reason"] == "kept by ana in Slack"
    assert not crons(team) and team.pool() == "forty" and len(team.slack.messages) == 1 and "Nothing undoes it any more" in m.words


def test_a_change_is_undone_from_the_channel_by_anyone(team):
    slack.save_settings("#oncall", ["U0000000001"])
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    team.slack.press("Undo now", by="eve", on=m)
    until(lambda: "*Undone*" in m.words)
    assert team.pool() == "10" and U.load(ref)["status"] == U.UNDONE and not crons(team)
    assert f"by <@{team.slack.user_id('eve')}>" in m.words and not m.buttons


def test_somebody_who_may_not_keep_hears_who_may_and_how_to_be_added(team, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "sams-laptop")
    sam, eve = team.slack.user_id("sam"), team.slack.user_id("eve")
    slack.save_settings("#oncall", [sam], names={sam: "sam"})
    team.listen()
    ref = team.change()
    m = team.said("Keep: sam ·")
    team.slack.press("Keep it", by="eve", on=m)
    who, said = until(lambda: team.slack.whispers and team.slack.whispers[-1])
    assert who == eve and f"Only <@{sam}> can keep changes from Slack. Nothing was done. Undo is open to everyone." in said
    assert "To add you, on sams-laptop: `sniffdog setup --slack --approver eve`" in said
    assert U.load(ref)["status"] == U.ARMED and len(m.buttons) == 2
    out = CliRunner().invoke(app, ["setup", "--slack", "--approver", "eve"])  # as it stands there: the press told who eve is
    assert out.exit_code == 0 and "only @sam and @eve can approve tests and keep changes" in " ".join(out.output.split())
    assert "Keep: sam, eve ·" in m.words  # and the message says so at once
    team.slack.press("Keep it", by="eve", on=m)
    until(lambda: "Kept" in m.words)
    assert U.load(ref)["reason"] == "kept by eve in Slack"


def test_the_window_that_listens_names_who_pressed_and_what_they_were_told(team):
    sam, notes = team.slack.user_id("sam"), []
    slack.save_settings("#oncall", [sam], names={sam: "sam"})
    team.listen().on_note = notes.append
    ref = team.change()
    m = team.said("Keep: sam")
    team.slack.press("Keep it", by="eve", on=m)
    until(lambda: notes)
    team.slack.press("Undo now", by="eve", on=m)
    until(lambda: len(notes) > 1)
    assert notes[0] == "eve was told: Only @sam can keep changes from Slack. Nothing was done. Undo is open to everyone."
    assert f"`{ref}` undone by @eve" in notes[1]


def test_everyone_may_keep_once_that_was_chosen(team):
    slack.save_settings("#oncall", ["everyone"])
    team.listen()
    team.change()
    m = team.said("Keep: anyone here")
    team.slack.press("Keep it", by="eve", on=m)
    until(lambda: "Kept" in m.words)


def test_while_nobody_is_named_there_is_the_command_to_keep_and_the_button_to_undo(team):
    slack.save_settings("#oncall", ["nobody"])
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    assert [b["text"]["text"] for b in m.buttons] == ["Undo now"] and f"Keep: `sniffdog try keep {ref}` · Undo: anyone here" in m.words
    with pytest.raises(slack.NotDone, match="Nobody can keep changes from Slack. Nothing was done"):  # an older message still has the button
        slack.act("try_keep", ref, team.slack.user_id("ana"), "ana")
    team.slack.press("Undo now", by="eve", on=m)
    until(lambda: "*Undone*" in m.words)


def test_a_message_names_at_most_four_and_counts_the_rest(team):
    ids = [f"U00000000{i}" for i in range(6)]
    slack.save_settings("#oncall", ids, names=dict(zip(ids, ["ana", "ben", "sam", "eve", "kim", "lou"])))
    assert slack.who_decides() == "ana, ben, sam, eve, 2 more"
    slack.save_settings("#oncall", ids[:2], names={ids[1]: "ben"})
    assert slack.who_decides() == "ben, 1 more"
    slack.remember(names={})
    assert slack.who_decides() == "2 named people"
    slack.save_settings("#oncall", ids[:1])
    assert slack.who_decides() == "1 named person"


def test_names_are_learned_from_presses_and_those_of_strangers_do_not_pile_up(team):
    slack.save_settings("#oncall", ["U00000000A"], names={"U00000000A": "ana"})
    for i in range(60):
        slack.met(f"U{i:09d}", f"p{i}")
    slack.met("U000000059", "renamed")
    names = slack.settings()["names"]
    assert len(names) <= 52 and names["U00000000A"] == "ana" and names["U000000059"] == "renamed" and "U000000001" not in names


def test_kept_is_only_said_when_nothing_can_undo_it_any_more(team):
    """The words are those of `sniffdog try keep`, because it is the same function."""
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    team.cluster.may = lambda verb, group, resource, ns: not (verb in ("delete", "patch") and resource == "cronjobs")
    team.slack.press("Keep it", by="ana", on=m)
    said = until(lambda: team.slack.whispers and team.slack.whispers[-1][1], 15)
    assert "could not be kept" in said and "still armed in the cluster and puts" in said and "kubectl" in said
    assert U.load(ref)["status"] == U.ARMED and crons(team)
    until(lambda: "could not be kept: its timer could not be removed" in m.words and len(m.buttons) == 2)


def test_a_timer_that_can_only_be_switched_off_keeps_the_change_and_that_is_said(team):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    team.cluster.may = lambda verb, group, resource, ns: not (verb == "delete" and resource == "cronjobs")
    team.slack.press("Keep it", by="ana", on=m)
    until(lambda: "*Kept* by <@" in m.words, 15)
    assert "switched off, is still in the cluster" in m.words and not m.buttons
    assert all(c["spec"]["suspend"] for c in team.cluster.objects[("batch/v1", "cronjobs")].values()) and U.load(ref)["cluster_timer"]["state"] == "off"


def test_a_timer_that_was_not_tried_out_yet_is_no_promise(team):
    team.cluster.runs_jobs = lambda job: False
    ref = threading.Thread(target=team.change, daemon=True)
    ref.start()
    m = team.said("Undone at")
    assert "Until the cluster has shown that it can do that by itself, only while the terminal stays open" in m.words
    team.cluster.runs_jobs = lambda job: True
    for (_, name), job in list(team.cluster.objects[("batch/v1", "jobs")].items()):
        if job["spec"].get("parallelism") != 0:
            team.cluster.add("batch/v1", "jobs", {**job, "status": {"succeeded": 1}})
    until(lambda: "only while the terminal" not in m.words, 20)
    ref.join(20)


def test_two_people_at_once_do_one_thing(team):
    team.listen()
    ref = team.change()
    m, slow, undone = team.said("Undone at"), threading.Event(), []
    real = try_cli.undo_all

    def undo_all(*a, **k):
        undone.append(1)
        slow.wait(5)
        return real(*a, **k)

    try_cli.undo_all = undo_all
    try:
        team.slack.press("Undo now", by="ana", on=m)
        until(lambda: undone)
        team.slack.press("Keep it", by="sam", on=m)
        assert "ana pressed a moment before you" in until(lambda: team.slack.whispers and team.slack.whispers[-1][1])
        slow.set()
        until(lambda: "*Undone*" in m.words)
        until(lambda: not slack_post.claim(ref, "nobody"))  # ana's press is through to its end
        slack_post.release(ref)
    finally:
        try_cli.undo_all = real
    team.slack.press("Undo now", by="sam", on=NS(**{**vars(m), "buttons": [{"text": {"text": "Undo now"}, "action_id": f"try_undo:{ref}", "value": "{}"}]}))
    assert "not on its undo timer any more: undone" in until(lambda: len(team.slack.whispers) > 1 and team.slack.whispers[-1][1])
    assert undone == [1] and U.load(ref)["status"] == U.UNDONE


def test_a_press_that_arrives_late_does_nothing(team):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    team.slack.press("Keep it", by="ana", on=m, sent=time.time() - 600)
    assert "10 minutes ago" in until(lambda: team.slack.whispers and team.slack.whispers[-1][1])
    assert U.load(ref)["status"] == U.ARMED and len(m.buttons) == 2


def test_a_clock_that_is_wrong_makes_no_press_late(team):
    team.slack.ahead = -900.0  # this computer is a quarter of an hour ahead of Slack
    team.listen()
    team.change()
    m = team.said("Undone at")
    team.slack.press("Keep it", by="ana", on=m, sent=team.slack.now())
    until(lambda: "Kept" in m.words)


def test_undoing_at_a_terminal_is_written_into_the_message(team):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    assert CliRunner().invoke(app, ["try", "undo", ref]).exit_code == 0
    until(lambda: "*Undone* at" in m.words)
    assert not m.buttons and len(team.slack.messages) == 1


def test_an_older_text_that_slack_takes_late_does_not_stand_there_in_the_end(team):
    ref = team.change()
    m = team.said("Undone at")
    until(lambda: not [t for t in threading.enumerate() if t.name == "slack-post"])
    late, sent = threading.Event(), threading.Event()

    def slow(method, p):
        if method == "chat.update" and not sent.is_set():
            sent.set()
            late.wait(20)

    team.slack.fault = slow
    slack_post._change(slack_post._rows("ref=?", ref)[0]["n"], shown="")  # there is something to bring up to date
    first = threading.Thread(target=slack_post.refresh, args=[ref])
    first.start()
    until(sent.is_set)
    assert CliRunner().invoke(app, ["try", "keep", ref]).exit_code == 0
    until(lambda: "*Kept* at" in m.words)
    late.set()
    first.join(20)
    assert "*Kept* at" in m.words and "unless somebody keeps it" not in m.words
    assert slack_post._rows("ref=?", ref)[0]["state"] == "closed"


def test_two_windows_that_refresh_at_once_come_to_rest(team):
    ref = team.change()
    m = team.said("Undone at")
    until(lambda: not [t for t in threading.enumerate() if t.name == "slack-post"])
    slack_post._change(slack_post._rows("ref=?", ref)[0]["n"], shown="")
    both = [threading.Thread(target=slack_post.refresh, args=[ref]) for _ in range(4)]
    [t.start() for t in both]
    [t.join(20) for t in both]
    calls = len(team.slack.calls)
    slack_post.refresh(ref)
    assert len(team.slack.calls) == calls and calls < 20 and "Undone at" in m.words  # nothing is left to bring up to date


def test_a_change_that_moved_on_is_not_thrown_away(team):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    dep = json.loads(json.dumps(team.cluster.get("apps/v1", "deployments", "checkout", "shop")))
    dep["spec"]["template"]["spec"]["containers"][0]["image"] = "checkout:2"
    dep["metadata"]["generation"] += 1
    team.cluster.add("apps/v1", "deployments", dep)
    team.slack.press("Undo now", by="ana", on=m)
    said = until(lambda: team.slack.whispers and team.slack.whispers[-1][1])
    assert "changed again after" in said and f"sniffdog try undo {ref} --force" in said
    assert U.load(ref)["status"] == U.ARMED and crons(team) and len(m.buttons) == 2


def test_no_button_is_shown_that_nobody_answers(team):
    ref = team.change()
    m = team.said("Undone at")
    assert not m.buttons and f"sniffdog try keep {ref}" in m.words
    one = team.listen()
    slack_post.refresh()
    assert [b["text"]["text"] for b in m.buttons] == ["Keep it", "Undo now"]
    one.stop()
    slack_post.refresh()
    assert not m.buttons


def as_shown(m):
    """A message as somebody has it on their screen, whatever becomes of it meanwhile."""
    return NS(**{**vars(m), "blocks": json.loads(json.dumps(m.blocks)), "buttons": m.buttons})


def elsewhere(team, monkeypatch, tmp_path):
    """The rest happens on another computer of the team that uses the same app and the same cluster."""
    there = tmp_path / "other-computer"
    there.mkdir()
    keys = (team.home / "llm-keys.json").read_text(encoding="utf-8")
    (there / "llm-keys.json").write_text(keys, encoding="utf-8")
    for module in (backends, llm):
        monkeypatch.setattr(module, "HOME", there)
    slack.save_settings("#oncall", [])
    return there


@pytest.fixture()
def tls(monkeypatch):
    """A cluster is told from another one by its certificate; the pretend one has none over plain http."""
    from backend.harness import kube

    monkeypatch.setattr(kube, "cluster_mark", lambda context=None: "ca:0011223344556677")


def test_a_press_that_reaches_another_computer_keeps_the_change_through_its_timer(team, tls, monkeypatch, tmp_path):
    team.listen()
    team.change()
    m = team.said("Undone at")
    shown = as_shown(m)
    team.listeners.pop().stop()
    elsewhere(team, monkeypatch, tmp_path)
    team.listen()
    team.slack.press("Keep it", by="ana", on=shown)
    until(lambda: "Kept" in m.words)
    assert all(c["spec"]["suspend"] for c in team.cluster.objects[("batch/v1", "cronjobs")].values()) and "is switched off" in m.words
    assert not m.buttons and f"<@{team.slack.user_id('ana')}>" in m.words and "unless somebody keeps it" not in m.words


def test_who_keeps_a_change_is_decided_where_it_was_made(team, tls, monkeypatch, tmp_path):
    """Ana changes something on a laptop; the team's server, which ben set up, holds the connection."""
    ana, ben = team.slack.user_id("ana"), team.slack.user_id("ben")
    slack.save_settings("#oncall", [ana], names={ana: "ana"})
    team.listen()
    team.change()
    m = team.said("Keep: ana ·")
    shown = as_shown(m)
    team.listeners.pop().stop()
    elsewhere(team, monkeypatch, tmp_path)
    slack.save_settings("#oncall", [ben], names={ben: "ben"})
    team.listen()
    team.slack.press("Keep it", by="ben", on=shown)
    said = until(lambda: team.slack.whispers and team.slack.whispers[-1][1])
    assert f"Only <@{ana}> can keep changes from Slack" in said and "`sniffdog setup --slack --approver ben`" in said
    assert not any(c["spec"].get("suspend") for c in team.cluster.objects[("batch/v1", "cronjobs")].values())
    team.slack.press("Keep it", by="ana", on=shown)
    until(lambda: "Kept" in m.words)
    assert f"*Kept* by <@{ana}>" in m.words and not m.buttons


def test_a_test_is_approved_by_who_was_named_on_the_computer_that_runs_it(team, monkeypatch):
    """It would start there, with the rights of the person there."""
    monkeypatch.setattr(socket, "gethostname", lambda: "bens-laptop")
    ana, ben, there = team.slack.user_id("ana"), team.slack.user_id("ben"), {"m": "another", "h": "anas-laptop"}
    slack.save_settings("#oncall", [ben], names={ben: "ben"})
    for action in ("referee_approve", "referee_reject"):
        why = slack.refusal(action, ana, "ana", "sub_1", {**there, "a": [ana]})
        assert f"Your press reached bens-laptop, where only <@{ben}> can approve and reject tests. Nothing was done. Press again" in why
        assert "Or on anas-laptop: `sniffdog referee approve sub_1`" in why
        why = slack.refusal(action, ben, "ben", "sub_1", {**there, "a": [ana]})
        assert f"Only <@{ana}> can approve and reject tests from Slack" in why and "To add you, on anas-laptop:" in why
    slack.approve_by([ana])
    assert slack.allowed("referee_approve", ana, "sub_1", {**there, "a": [ana]})


def test_a_message_opens_nothing_that_the_computer_with_the_change_keeps_closed(team):
    sam, eve = team.slack.user_id("sam"), team.slack.user_id("eve")
    slack.save_settings("#oncall", [sam])
    ref = team.change()
    for origin in ({"m": "another", "a": [eve]}, {"m": "another", "a": ["everyone"]}, {"m": "another"}, {"m": "another", "a": eve},
                   {"m": slack_post.machine(), "a": [eve]}, {"a": [eve]}, {}):
        assert not slack.allowed("try_keep", eve, ref, origin), origin
    slack.approve_by([eve])
    assert slack.allowed("try_keep", eve, ref, {"m": slack_post.machine(), "a": [sam]})  # named since the message was written
    slack.save_settings("#oncall", [sam])
    assert not slack.allowed("try_keep", eve, "ch_none00", {"m": "another"})  # from a computer where nobody chose: this one's list
    with pytest.raises(slack.NotDone, match="another version of Sniffdog"):  # and nothing about approvers
        slack.act("try_later", ref, eve, "eve")
    assert slack.allowed("try_keep", eve, "ch_none00", {"m": "another", "a": ["everyone"]}) and slack.allowed("try_undo", eve, ref)


def test_a_press_that_reaches_another_computer_undoes_it_through_its_timer(team, tls, monkeypatch, tmp_path):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    shown = as_shown(m)
    team.listeners.pop().stop()
    elsewhere(team, monkeypatch, tmp_path)
    team.listen()

    def work():
        job = until(lambda: next((j for (_, n), j in team.cluster.objects[("batch/v1", "jobs")].items() if n.endswith("-now")), None))
        assert job["spec"]["template"]["spec"]["initContainers"] and job["metadata"]["labels"][U.UNDO_LABEL] == ref
        team.cluster.add("batch/v1", "jobs", {**job, "status": {"succeeded": 1}})

    threading.Thread(target=work).start()
    team.slack.press("Undo now", by="ana", on=shown)
    until(lambda: "the cluster ran the undo" in m.words)


@pytest.mark.parametrize("what", ["keep", "undo"])
def test_the_terminal_that_watches_hears_what_was_decided_elsewhere(team, what):
    ref = team.change()
    rec, clients = U.load(ref), try_cli.CLIENTS(None)
    m = team.said("Undone at")
    if what == "keep":
        assert U.keep_from_elsewhere(clients, "shop", ref, "ana in Slack") == ""
    else:
        team.cluster.runs_jobs = lambda job: True
        assert U.undo_from_elsewhere(clients, "shop", ref, "ana in Slack", patience=10) == ""
    assert try_cli.watch(rec, [U.Change.from_dict(c) for c in rec["changes"]], clients, None, "", auto=True) == {"keep": U.KEPT, "undo": U.UNDONE}[what]
    assert team.pool() == "40" and U.load(ref)["reason"] == {"keep": "kept by ana in Slack", "undo": "undone by ana in Slack"}[what]
    assert not crons(team)  # the computer that made it took its timer away
    until(lambda: {"keep": "*Kept* by ana at <!date^", "undo": "*Undone* by ana at <!date^"}[what] in m.words)
    until(lambda: slack_post._rows("ref=?", ref)[0]["state"] == "closed")


def test_a_timer_that_is_merely_gone_keeps_nothing(team):
    """Anybody may have taken it away, by mistake as well: whoever watches still undoes the change at its time."""
    ref = team.change()
    clients = try_cli.CLIENTS(None)
    before = dict(team.cluster.objects[("batch/v1", "cronjobs")])
    team.cluster.objects[("batch/v1", "cronjobs")].clear()
    team.cluster._lists.clear()
    assert U.ended_elsewhere(clients, "shop", ref) == ("", "") and not try_cli.ended_elsewhere(U.load(ref), clients)
    team.cluster.objects[("batch/v1", "cronjobs")].update(before)
    team.cluster._lists.clear()
    team.cluster.may = lambda verb, group, resource, ns: resource != "cronjobs"
    assert U.ended_elsewhere(clients, "shop", ref) == ("", "")


def test_a_timer_that_can_not_be_switched_off_whole_is_switched_on_again(team):
    ref = team.change()
    clients = try_cli.CLIENTS(None)
    one = next(iter(team.cluster.objects[("batch/v1", "cronjobs")].values()))
    team.cluster.add("batch/v1", "cronjobs", {**json.loads(json.dumps(one)), "metadata": {**one["metadata"], "name": "zz-second"}})
    team.cluster.fault = lambda method, path: (500, {"message": "no"}, {}) if method == "PATCH" and "zz-second" in path else None
    assert U.keep_from_elsewhere(clients, "shop", ref, "ana in Slack")
    assert not any((c["spec"].get("suspend")) for c in team.cluster.objects[("batch/v1", "cronjobs")].values())
    assert U.ended_elsewhere(clients, "shop", ref) == ("", "")


def test_a_press_for_a_cluster_this_computer_does_not_know_says_where_to_go(team, monkeypatch, tmp_path):
    team.listen()
    ref = team.change()
    m = team.said("Undone at")
    shown = as_shown(m)
    team.listeners.pop().stop()
    elsewhere(team, monkeypatch, tmp_path)
    team.listen()
    team.slack.press("Keep it", by="ana", on=shown)
    said = until(lambda: team.slack.whispers and team.slack.whispers[-1][1])
    assert "Press again" in said and f"sniffdog try keep {ref}" in said and crons(team)


def test_people_of_another_company_in_a_shared_channel_press_nothing(team):
    team.listen()
    team.change()
    until(lambda: team.slack.messages)
    m = team.slack.last
    out = slack.press({"user": {"id": "U0STRANGER", "team_id": "T9OTHER", "username": "sam"}, "team": {"id": "T0ACME"},
                       "actions": [{"action_id": m.buttons[1]["action_id"], "value": m.buttons[1]["value"], "action_ts": str(time.time())}]})
    assert out[0][2] is False and "another company" in out[0][1] and team.pool() == "40"
    assert not slack.settings().get("names")  # `--approver sam` never means somebody of another company
