"""`sniffdog` with nothing typed after it: the first minute, and every day after (sniffdog/hello.py)."""

import io
import json
from types import SimpleNamespace

import pytest
from rich.console import Console

from sniffdog import backends, brief_cli, cli, connect, connect_cli, hello, kit, looks, telemetry, tui
from sniffdog.ui import THEME


def finding(title="Cluster DNS is down", severity="broken", **kw):
    return {"check": "dns", "ref": "kube-system/deployment/coredns", "severity": severity, "title": title, "cause": "OOMKilled",
            "next_step": "raise the limit", "command": "kubectl -n kube-system get pods", "also": [], "area": "dns",
            "evidence": ["OOMKilled twice"], **kw}


def brief(findings=(), casualties=(), heading=(), not_checked=()):
    return {"cluster": {"findings": list(findings), "checked": {"dns": 80}, "not_checked": list(not_checked)},
            "casualties": list(casualties), "heading": list(heading), "totals": {"workloads": 12, "restarts": 0}}


DEATH = {"ref": "shop/web", "cause": "OOMKilled", "headline": "OOMKilled 3 times", "still_dying": False, "next_step": "sniffdog tune"}


@pytest.fixture
def desk(monkeypatch, tmp_path):
    """Someone at a terminal with a cluster. ``go(b, *typed)`` is one `sniffdog`; returns what was shown."""
    d = SimpleNamespace(chats=[], homes=0, asked=0, connected=0, problem=None)
    monkeypatch.setattr(backends, "HOME", tmp_path)
    monkeypatch.setattr(connect, "_path", lambda: tmp_path / "connect.json")
    monkeypatch.setattr(telemetry, "event", lambda *a, **k: None)
    monkeypatch.setattr(telemetry, "identity", lambda: d.__dict__.setdefault("me", {}))
    monkeypatch.setattr(telemetry, "_add", lambda **more: d.__dict__.update(me={**d.__dict__.get("me", {}), **more}))
    monkeypatch.setattr(telemetry, "stats_enabled", lambda: True)
    monkeypatch.setattr(telemetry, "registered", lambda: False)
    monkeypatch.setattr(kit, "kube", lambda **k: SimpleNamespace(context="prod"))
    monkeypatch.setattr("backend.harness.kube.current_context", lambda *a: "prod")
    monkeypatch.setattr(cli, "warm_up", lambda: None)
    monkeypatch.setattr(cli, "chat", lambda model, resume, first: d.chats.append(first))
    monkeypatch.setattr(tui, "run", lambda: d.__dict__.update(homes=d.homes + 1))
    monkeypatch.setattr(cli, "_register_first_run", lambda: d.__dict__.update(asked=d.asked + 1))
    monkeypatch.setattr(connect_cli, "run", lambda **k: d.__dict__.update(connected=d.connected + 1))

    def go(b, *typed):
        out = io.StringIO()
        monkeypatch.setattr(kit, "console", lambda *a, **k: Console(file=out, width=160, theme=THEME))

        def collect(clients, window, **k):
            assert k["cluster"] is True
            if d.problem:
                raise d.problem
            return b, None

        monkeypatch.setattr(brief_cli, "collect", collect)
        lines = iter(typed)

        def read(_):
            try:
                return next(lines)
            except StopIteration:
                raise EOFError from None

        hello.run(read)
        return out.getvalue()

    d.go = go
    return d


def test_the_first_run_shows_something_true_before_it_asks_anything(desk):
    out = desk.go(brief([finding()]), "q")
    assert out.index("Cluster DNS is down") < out.index("explain it and plan a fix")
    for said in ("OOMKilled", "raise the limit", "-n kube-system get pods", "12 workloads · 80 checks"):
        assert said in out
    assert desk.connected == 0 and desk.asked == 1  # no setup; the email is offered once, at the end
    desk.go(brief([finding()]), "q")
    assert desk.asked == 1


def test_what_is_counted_is_said_once_and_first(desk):
    out = desk.go(brief([finding()]), "q")
    assert out.index("SNIFFDOG_TELEMETRY=off") < out.index("Cluster DNS is down")
    assert "SNIFFDOG_TELEMETRY" not in desk.go(brief(), "q")


def test_enter_asks_the_agent_about_the_finding(desk):
    desk.go(brief([finding()]), "")
    assert "Cluster DNS is down" in desk.chats[0] and "OOMKilled" in desk.chats[0]


def test_any_question_in_your_own_words(desk):
    desk.go(brief([finding()]), "why is checkout slow?")
    assert desk.chats == ["why is checkout slow?"]


def test_the_most_urgent_thing_is_the_card_and_the_rest_are_lines(desk):
    all_ = brief([finding("Volume is filling", "at_risk", cause="it grows"), finding("Nodes are down", cause="no power")], [DEATH])
    out = desk.go(all_, "q")
    assert out.index("Nodes are down") < out.index("Volume is filling") and "no power" in out and "it grows" not in out
    out = desk.go(all_, "2", "")
    assert "it grows" in out and "Nodes are down" in desk.chats[0]


def test_many_findings_do_not_become_a_wall(desk):
    out = desk.go(brief([finding(f"Thing {i}", ref=f"a/pod/{i}") for i in range(20)]), "q")
    assert "Thing 3" in out and "Thing 4" not in out and "and 16 more" in out and len(out.splitlines()) < 32


def test_the_strip_says_how_each_part_is_without_colour():
    b = brief([finding(), finding("x", "at_risk", area="storage")])
    b["cluster"]["checked"] = {"dns": 7, "storage": 9, "nodes": 10}
    out = io.StringIO()
    looks.strip(Console(file=out, width=100, theme=THEME, no_color=True), b)
    for said in ("● DNS", "▲ Storage", "✓ Nodes", "? Jobs", "✓ Workloads"):
        assert said in out.getvalue()


def test_the_keys_never_break_in_the_middle():
    con = Console(file=io.StringIO(), width=50)
    rows = looks.keys(con, ("⏎", "explain it and plan a fix"), ("2", "open the others"), ("h", "home"), ("q", "quit"))
    assert len(rows) > 1 and all(len(r) <= 50 for r in rows) and "q  quit" in rows[-1].plain


def test_a_quiet_cluster_is_said_plainly_and_offers_practice(desk):
    out = desk.go(brief(), "")
    assert "Nothing is wrong" in out and "practise" in out and "practice incident" in desk.chats[0]


def test_what_could_not_be_read_is_not_called_fine(desk):
    out = desk.go(brief(not_checked=[{"check": "a", "area": "dns", "why": "pods: no permission"}]), "q")
    assert "Nothing is wrong" not in out and "in what could be read" in out and "1 could not be made" in out


def test_every_day_after_it_says_what_changed(desk):
    assert "since you last looked" not in desk.go(brief([finding()]), "q")
    assert "nothing has changed" in desk.go(brief([finding()]), "q")
    assert "1 new, 1 gone" in desk.go(brief([finding(ref="node/n1")]), "q")


def test_what_is_remembered_says_nothing_about_the_cluster(desk, tmp_path):
    desk.go(brief([finding()]), "q")
    kept = (tmp_path / "seen.json").read_text(encoding="utf-8")
    assert json.loads(kept) and not any(w in kept for w in ("prod", "coredns", "dns"))
    (tmp_path / "seen.json").write_text("[broken", encoding="utf-8")
    desk.go(brief([finding()]), "q")


def test_without_a_cluster_the_first_run_helps_to_connect_one(desk):
    desk.problem = ConnectionError("refused")
    out = desk.go(brief(), "q")
    assert desk.connected == 1 and "sniffdog connect" in out and desk.chats == []
    assert not connect.ran_before() or desk.asked == 0


def test_after_logging_in_enter_looks_again(desk, monkeypatch):
    """The cluster did not answer; the person logs in (or starts the VPN) in another window and comes back."""
    desk.problem = ConnectionError("refused")
    monkeypatch.setattr(kit, "forget", lambda: desk.__dict__.update(problem=None))  # by the second look it answers
    monkeypatch.setattr(connect_cli, "run", lambda **k: [])
    out = desk.go(brief([finding()]), "", "q")
    assert "try again" in out and out.index("try again") < out.index("Cluster DNS is down")


def test_home_is_one_key_away(desk):
    desk.go(brief([finding()]), "h")
    assert desk.homes == 1 and desk.chats == []


def test_the_home_screen_shows_the_cluster_and_never_runs_advice(monkeypatch):
    """Enter on a died workload runs its command after showing it. A cluster finding's next step is a sentence: it asks."""
    import asyncio

    ran, asked = [], []
    for quiet in ("refresh_brief", "refresh_changes", "refresh_lists"):
        monkeypatch.setattr(tui.Home, quiet, lambda self: None)
    monkeypatch.setattr(tui.Home, "run_cli", lambda self, *a, **k: ran.append(a))
    monkeypatch.setattr(tui.Home, "_next_step", lambda self, item: ran.append(item))
    monkeypatch.setattr(tui.Home, "action_ask", lambda self: asked.append(self._selected("now-table")[1]["title"]))

    async def go():
        app = tui.Home()
        async with app.run_test(size=(140, 45)) as pilot:
            b = {**brief([finding()]), "still_dying": 0, "window": {"words": "Last 24 hours", "seconds": 86400}, "also_noticed": []}
            app._show_brief({"ok": True, "b": b, "context": "prod", "now": 0.0})
            await pilot.pause()
            table = app.query_one("#now-table")
            assert table.row_count == 1
            table.focus()
            await pilot.press("enter")
            await pilot.pause()

    asyncio.run(go())
    assert asked == ["Cluster DNS is down"] and ran == []


def test_one_problem_is_told_once(desk):
    """The cluster check and the brief may both see the same Deployment: one card, with both facts."""
    b = brief([finding("2 of 2 pods of Deployment shop/web run out of memory", "at_risk", ref="shop/deployment/web")], [DEATH])
    (t,) = hello.things(b)
    assert t["also"] == ["OOMKilled 3 times"]
    assert len(hello.things(brief([finding(ref="shop/deployment/other")], [DEATH]))) == 2
