"""What a person sees, hears and is told: alibis, backtests, the pod that tells its story, races, nights, sound, recordings."""

import asyncio
import contextlib
import io
import json
import math
import random
import time
import wave
from types import SimpleNamespace as NS

import pytest

from sniffdog import afterlife, alibi, backtest, film, guard, kit, listen, presence, race, scars, sleep
from sniffdog import guard_context as C
from sniffdog import mcp as M

from .test_ask_person import FIX, chat, data, measured  # noqa: F401
from .test_referee_cli import workspace  # noqa: F401


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "none"))
    from sniffdog import backends

    monkeypatch.setattr(backends, "HOME", tmp_path)
    return tmp_path


@pytest.fixture()
def fast(monkeypatch):
    """Tests of fixes take minutes; here the harness's clock jumps instead of waiting."""
    from backend.harness import local

    from .harness_helpers import FakeClock

    build = local.build_local_harness

    def quick(*a, **k):
        h, clock = build(*a, **k), FakeClock()
        h._clock, h._sleep = clock.now, clock.sleep
        return h

    monkeypatch.setattr(local, "build_local_harness", quick)


def at(hour, day=10):
    return time.mktime((2026, 12, day, hour, 30, 0, 0, 0, -1))


# ── was it me? ────────────────────────────────────────────────────────────────

def errors(begin, n=240, step=30.0, high=8.0, seed=1):
    r = random.Random(seed)
    return [i * step for i in range(n)], [max(0.0, (high if i * step >= begin else 0.5) + r.gauss(0, 0.2)) for i in range(n)]


def verdict(roll_at, begin=3600, compared=None):
    t, v = errors(begin)
    return alibi.judge({"at": roll_at, "words": ["image a → b"]}, alibi.onset(t, v, 1.0), compared, metric="error_rate",
                       symptom="shop/api", mine="shop/api", window="2 hours")["verdict"]


def test_only_trouble_that_came_first_is_an_alibi():
    assert verdict(3600 + 900) == "alibi"
    assert verdict(3600 - 1500) == "suspect"  # on timing alone
    assert verdict(3600) == "cant_tell"
    assert verdict(3600 - 1500, compared={"old": 8, "new": 8, "readings": 9, "points_to": "both the same"}) == "points_away"
    assert verdict(3600 - 1500, compared={"old": 0.5, "new": 8, "readings": 9, "points_to": "new version is worse"}) == "suspect"


def test_a_quiet_or_drifting_metric_blames_nobody():
    r, x, drift = random.Random(3), 0.0, []
    for _ in range(400):
        x = 0.9 * x + r.gauss(0, 0.2)
        drift.append(max(0.0, 2 + x))
    assert alibi.onset([i * 30.0 for i in range(400)], drift, 1.0) is None
    assert alibi.onset([0.0, 30.0], [1.0, None], 1.0) is None


def test_side_by_side_needs_readings_of_both():
    assert alibi.side_by_side([None] * 9, [5.0] * 9, 1.0) is None
    assert alibi.side_by_side([1.0] * 9, [6.0] * 9, 1.0)["points_to"] == "new version is worse"
    assert alibi.side_by_side([6.0] * 9, [6.2] * 9, 1.0)["points_to"] == "both the same"


# ── backtests ─────────────────────────────────────────────────────────────────

def test_more_memory_for_a_leak_only_buys_time():
    leak = [100 + 412 * i / 99 for i in range(100)]
    found = backtest.lives(leak * 2 + leak[:20], [0] * 100 + [1] * 100 + [2] * 20, [512] * 220, [None] * 100 + [1] * 120)
    assert [life.ended for life in found] == ["oom", "oom", "alive"]
    r = backtest.replay(found, 1024, 60)
    assert (r["oom"], r["only_later"], r["unknown"]) == (2, 2, 0) and 1.9 < r["later_hours"] < 2.2
    assert backtest.sentence(r, 1024, 512, 7)[0] == "buys_time"


def test_a_sudden_death_is_unknown_never_prevented():
    r = backtest.replay([backtest.Life([150.0] * 60 + [480.0], 512, "oom")], 1024, 60)
    verdict_, says = backtest.sentence(r, 1024, 512, 7)
    assert verdict_ == "unknown" and "can't say" in says


def test_a_lower_limit_that_would_have_killed_says_so():
    r = backtest.replay([backtest.Life([200.0, 300.0, 250.0], 512, "alive")], 256, 60)
    assert backtest.sentence(r, 256, 512, 7)[0] == "would_kill"


# ── nights ────────────────────────────────────────────────────────────────────

def test_a_night_is_given_back_only_when_nothing_else_went_down_in_it():
    deaths = [(at(3, 1), "shop/a", 1), (at(3, 2), "shop/a", 2), (at(23, 3), "shop/a", 1), (at(2, 4), "shop/b", 1),
              (at(14, 5), "shop/c", 9)]
    r = sleep.rank(deaths, 14)
    assert r["bad_nights"] == 3  # the evening of the 3rd and the small hours of the 4th are one night; the afternoon is none
    assert r["fix_in_this_order"][0] == {"fix": "shop/a", "quiet_nights_given_back": 2}
    assert r["fix_in_this_order"][1] == {"fix": "shop/b", "quiet_nights_given_back": 1}
    assert "Fix shop/a and 2 of them would have been quiet" in sleep.sentence(r)
    assert "right" in sleep.sentence(sleep.rank([], 14))


def test_night_mode_speaks_once_a_session_and_the_morning_hears_of_it(home, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_NIGHT_MODE", "on")  # the default for people; the suite turns it off
    s = C.State()
    assert presence.night_touch(s, at(14)) == ""
    assert "03:30" in presence.night_touch(s, at(3)) and presence.night_touch(s, at(3) + 60) == ""
    presence.night_touch(C.State(), at(3) + 1800)
    lines = "\n".join(presence.welcome_back(at(9)))
    assert "up last night from 03:30 to 04:00 (30 min)" in lines
    assert presence.welcome_back(at(9)) == []  # told once


def test_night_mode_can_be_turned_off(home, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_OPTION_NIGHT_MODE", "off")
    assert presence.night_touch(C.State(), at(3)) == ""


def hook(event, monkeypatch):
    out = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "s", **event})))
    with contextlib.redirect_stdout(out):
        guard.main()
    return json.loads(out.getvalue())["hookSpecificOutput"] if out.getvalue() else {}


def test_night_mode_reaches_claude_with_the_first_cluster_command_only(home, monkeypatch):
    monkeypatch.setattr(presence, "night_touch", lambda state, now=None: "be calm")
    read = {"hook_event_name": "PreToolUse", "tool_name": "Bash"}
    assert "be calm" in hook({**read, "tool_input": {"command": "kubectl get pods"}}, monkeypatch)["additionalContext"]
    assert hook({**read, "tool_input": {"command": "ls ~/kubectl-notes"}}, monkeypatch) == {}
    asked = hook({**read, "tool_input": {"command": "kubectl delete ns shop"}}, monkeypatch)
    assert asked["permissionDecision"] == "ask" and "be calm" in asked["additionalContext"]  # the decision is untouched


# ── since you last looked ─────────────────────────────────────────────────────

def test_coming_back_tells_what_was_missed(home, monkeypatch):
    from backend.harness import journal

    from sniffdog.blackbox import Store

    now = time.time()
    monkeypatch.setattr(presence, "NIGHT", range(0))
    presence.here(now - 8 * 3600)
    store = Store()
    for i in range(3):
        add_death(store, now - 3600 * (i + 1))
    journal.write("try.kept", "memory limit 256Mi → 512Mi", ref="ch_1", namespace="shop", workload="checkout")
    lines = "\n".join(presence.welcome_back(now))
    assert "8 hours ago" in lines and "shop/checkout went down 3 times (OOMKilled)" in lines
    presence.here(now)
    assert presence.welcome_back(now + 600) == []  # a short break is no absence


def add_death(store, when, logs=("starting", "fatal: heap exhausted")):
    store.con.execute("INSERT INTO deaths (namespace, workload, pod, container, reason, exit_code, finished, recorded, logs, restart_count) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?)", ("shop", "checkout", "checkout-7d9f8b6c5d-x2k9p", "app", "OOMKilled", 137, when,
                                              when, json.dumps(list(logs)), int(when) % 100000))
    store.con.commit()


# ── the race ──────────────────────────────────────────────────────────────────

def test_a_run_leaves_a_race_behind_and_the_same_verdict(chat, fast):  # noqa: F811
    async def script(c):
        return data(await c.call_tool("submit_fix", {**FIX, "sure_pct": 80}))

    sid = chat.talk(script)["submission_id"]
    assert race.shots_on(sid)[0]["who"] == "claude" and race.shots_on(sid)[0]["works"] is True
    result = chat.backend.referee_approve(sid)
    r = C._read(f"races/{sid}.json")
    assert r["phase"] == "done" and r["workload"] == "shop/checkout" and r["metric"] == "error_rate"
    assert r["verdict"]["outcome"] == chat.backend.referee_view(sid)["outcome"]
    assert result
    assert race.shots_on(sid)[0]["right"] is None  # a simulated test settles no call


def test_a_race_that_cannot_be_written_never_stops_a_test(chat, fast, monkeypatch):  # noqa: F811
    monkeypatch.setattr(race, "Race", lambda *a, **k: 1 / 0)

    async def script(c):
        return data(await c.call_tool("submit_fix", FIX))

    sid = chat.talk(script)["submission_id"]
    chat.backend.referee_approve(sid)
    assert chat.backend.referee_view(sid)["outcome"] not in ("awaiting_approval", "running")


CONTRACT = {"id": "fix_1", "actions": [{"kind": "patch_container", "namespace": "shop", "target": "checkout",
                                        "container_patch": {"container": "app", "image": "shop/checkout:2"}}],
            "expectations": [{"metric": "error_rate", "comparator": "drop_pct", "value": 15, "within_seconds": 600}]}


def running(readings):
    clock = {"t": time.time()}
    r = race.Race("sub_1", CONTRACT, now=lambda: clock["t"])
    r.event({"type": "canary_started", "metadata": {"arms": {"treatment": {"entity": "T"}, "control": {"entity": "C"}}}})
    r.event({"type": "canary_ready"})
    for _ in range(readings):
        clock["t"] += 5
        r.reading("T", "error_rate", 0.5)
        r.reading("C", "error_rate", 5.0)
    return r


def test_only_whole_readings_count(home):
    r = running(2)
    r.reading("T", "error_rate", 1.0)
    r.reading("C", "error_rate", None)  # the other copy had no reading: this step is dropped
    r.reading("T", "error_rate", 2.0)
    r.reading("C", "error_rate", 6.0)
    r.reading("somebody else", "error_rate", 9.0)
    assert [(p["fix"], p["same"]) for p in r.data["points"]] == [(0.5, 5.0), (0.5, 5.0), (2.0, 6.0)]


def test_calling_it(home):
    r = running(0)
    assert guard.ask(["call", "sub_1", "works"]) == 0
    assert race.call("sub_1", "claude", False, 30)
    shown = presence.pulse()["race"]
    assert shown["called"] and {c["who"]: c["works"] for c in shown["calls"]} == {"you": True, "claude": False}
    r.finish({"outcome": "confirmed", "evidence": "causal", "sentence": "Proven."})
    assert race.record("you") == {"who": "you", "called": 1, "right": 1}
    assert "You said it would work: right. 1 of 1 so far." in race.how_it_went("sub_1")
    assert guard.ask(["call", "sub_1", "fails"]) == 1  # too late


def test_the_agents_call_is_hidden_until_you_made_yours(home):
    running(1)
    race.call("sub_1", "claude", True, 90)
    assert presence.pulse()["race"]["calls"] == [{"who": "claude", "works": None}]


def test_calls_close_after_a_minute_of_readings(home):
    running(race.OPEN_POINTS)
    assert race.call("sub_1", "you", True) is False and presence.pulse()["race"]["open"] is False


def test_the_agent_hears_how_good_its_own_confidence_is(home):
    for i in range(6):
        race.call(f"sub_{i + 10}", "claude", True, 90)
        race.settle(f"sub_{i + 10}", "confirmed" if i < 2 else "refuted", "causal")
    assert "the fix worked 2 times" in race.mirror("claude", 85)
    assert race.mirror("claude", 20) == ""


def test_a_vanished_test_is_not_shown_forever(home):
    r = running(3)
    assert race.current()["id"] == "sub_1"
    assert race.current(now=time.time() + 3600) is None
    r.finish({"outcome": "awaiting_approval"})
    assert race.current() is None


def test_the_pulse_answers_on_an_empty_machine(home, capsys):
    assert guard.ask(["pulse"]) == 0
    p = json.loads(capsys.readouterr().out)
    assert p["race"] is None and p["again"] == 60


def test_the_pulse_is_quick_only_while_something_can_happen(home, monkeypatch):
    now, row = 1_000_000.0, {"id": "sub_1", "namespace": "shop", "deployment": "web", "what": "image to web:2"}

    def waits_since(seconds):
        monkeypatch.setattr(presence.C, "submissions", lambda *a, **k: [{**row, "created_at": now - seconds}])
        p = presence.pulse(now)
        assert [w["id"] for w in p["waiting"]] == ["sub_1"]
        return p["again"]
    assert [waits_since(60), waits_since(86400)] == [12, 60]


# ── sound ─────────────────────────────────────────────────────────────────────

def loudness(samples, a, b):
    import numpy as np

    part = samples[int(len(samples) * a):int(len(samples) * b)]
    return float(np.sqrt(np.mean(part ** 2)))


def test_errors_are_heard_and_a_fixed_copy_goes_quiet(home):
    bad = listen.voice([], [], [0.0] * 50 + [10.0] * 50, seconds=4)
    assert loudness(bad, 0.6, 0.9) > 1.5 * loudness(bad, 0.1, 0.4)
    running(20)
    out = listen.race("sub_1", aloud=False)
    with wave.open(out["file"]) as f:
        assert (f.getnchannels(), f.getframerate()) == (2, listen.RATE) and abs(f.getnframes() / listen.RATE - 20) < 0.1
        import numpy as np

        both = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").reshape(-1, 2) / 32768
    assert loudness(both[:, 0], 0.3, 0.7) > loudness(both[:, 1], 0.3, 0.7)  # left: without the fix
    assert "no verdict yet" in out["verdict"]


def test_silence_and_gaps_are_fine():
    assert len(listen.voice([], [], [], seconds=1)) == listen.RATE
    assert not any(math.isnan(x) for x in listen.voice([None, 3, None], [None, None], [None], [0.0, 1.0], seconds=1))


# ── recordings ────────────────────────────────────────────────────────────────

def test_a_recording_holds_the_cluster_as_data_never_as_markup(home):
    f = film._finish({"title": "</script><img onerror=x>", "where": "a", "start": 0, "end": 60, "strips": [], "traffic": [], "closing": "",
                      "events": [{"at": 5, "kind": "death", "what": "Error", "more": "<script>alert(1)</script>"}]})
    page = film.render(f)
    assert "<img onerror" not in page and "<script>alert" not in page
    assert "http" not in page.replace("http-equiv", "")  # it loads nothing from anywhere


def test_a_test_can_be_replayed(home):
    running(12)
    out = film.make(sid="sub_1", show=False)
    page = open(out["file"], encoding="utf-8").read()
    assert "With the fix" in page and out["strips"] == ["Error rate"]
    with pytest.raises(ValueError, match="no test"):
        film.make(sid="sub_nope", show=False)


# ── a whole cluster's worth, through the fakes ────────────────────────────────

@pytest.fixture()
def cluster(home, monkeypatch):
    """A Deployment that was rolled out 100 minutes ago and has leaked since, with a Prometheus that saw it."""
    now = time.time()
    rolled = now - 6000

    class Prom:
        label = "prometheus"

        def query_for(self, entity, name):
            return f"{name}{{{entity}}}"

        def _value(self, q, t):
            if "error_rate" in q:
                return 9.0 if t > rolled + 900 else 0.4 + 0.1 * math.sin(t)
            if "requests_per_second" in q:
                return 50.0
            if "p99_latency" in q:
                return 400.0 if t > rolled + 900 else 100.0 + math.sin(t)
            return None

        def range(self, q, start, end, step):
            return [self._value(q, start + i * step) for i in range(int(round((end - start) / step)) + 1)]

        def range_all(self, q, start, end, step):
            n = int(round((end - start) / step)) + 1
            ts = [start + i * step for i in range(n)]
            if "working_set" in q:
                return [({"pod": "checkout-7d9f8b6c5d-x2k9p"}, [100 + ((t - start) % 36000) / 36000 * 412 for t in ts])]
            if "restarts_total" in q and "increase" not in q and "count(" not in q:
                return [({"pod": "checkout-7d9f8b6c5d-x2k9p"}, [float(int((t - start) // 36000)) for t in ts])]
            if "resource_limits" in q:
                return [({"pod": "checkout-7d9f8b6c5d-x2k9p"}, [512.0] * n)]
            if "last_terminated" in q:
                return [({"pod": "checkout-7d9f8b6c5d-x2k9p"}, [1.0] * n)]
            if q.startswith("count("):
                return [({}, [1.0] * n)]
            if "increase" in q:
                return [({"namespace": "shop", "pod": "checkout-7d9f8b6c5d-x2k9p"},
                         [1.0 if time.localtime(t).tm_hour == 3 and time.localtime(t).tm_min < 30 else None for t in ts])]
            return []

    def rs(name, made, image):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(made))
        return {"metadata": {"name": name, "namespace": "shop", "creationTimestamp": stamp,
                             "ownerReferences": [{"kind": "Deployment", "name": "checkout"}]},
                "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}}}

    sets = [rs("checkout-6b5c4d8f7g", now - 9e5, "shop/checkout:1"), rs("checkout-7d9f8b6c5d", rolled, "shop/checkout:2")]
    from sniffdog import brief_cli

    monkeypatch.setattr(brief_cli, "_items", lambda found: found)
    apps = NS(list_namespaced_replica_set=lambda ns: sets if ns == "shop" else [],
              read_namespaced_deployment=lambda n, ns: NS(spec=NS(template=NS(spec=NS(containers=[NS(name="app")])))))
    monkeypatch.setattr(kit, "kube", lambda **k: NS(apps=apps))
    monkeypatch.setattr(kit, "metrics", lambda k: Prom())
    return NS(now=now, rolled=rolled)


def test_the_questions_answered_from_a_cluster(cluster, home):
    mine = alibi.was_it_me("shop", "checkout", hours=4)
    assert mine["verdict"] in ("suspect", "points_away") and mine["metric"] == "error_rate"
    assert alibi.was_it_me("shop", "cart", "shop/checkout", hours=4)["verdict"] == "alibi"
    back = backtest.memory_limit("shop", "checkout", "1Gi", days=3)
    assert back["verdict"] == "buys_time" and "Look for the leak" in back["sentence"]
    nights = sleep.report(7)
    assert nights["thieves"][0]["workload"] == "shop/checkout" and nights["bad_nights"] >= 6
    heard = listen.workload("shop", "checkout", 4, aloud=False)
    assert any("errors" in m["what"] for m in heard["listen_for"])
    from sniffdog.blackbox import Store

    add_death(Store(), cluster.now - 1200)
    made = film.make("shop", "checkout", 4, show=False)
    assert made["title"] == "checkout went down once" and made["deaths"] == 1 and made["changes"] == 1
    assert "heap exhausted" in open(made["file"], encoding="utf-8").read() and "log line" in made["before_sharing"]


# ── scars ─────────────────────────────────────────────────────────────────────

SCAR = {"id": "sub_9", "when": time.time() - 9 * 86400, "by": "claude", "namespace": "shop", "deployment": "checkout",
        "container": "app", "why": "errors rose", "together": False}


def test_a_value_production_rejected_is_recognised_in_an_edit(tmp_path, monkeypatch):
    known = [{**SCAR, "kind": "image", "key": "image", "value": "shop/checkout:2.4.0"},
             {**SCAR, "kind": "env", "key": "POOL_SIZE", "value": "200"},
             {**SCAR, "kind": "resource", "key": "limits.memory", "value": "256Mi"}]
    monkeypatch.setattr(scars, "scars", lambda limit=400: known)
    f = tmp_path / "checkout.yaml"
    f.write_text("name: checkout\nimage: shop/checkout:2.3.9\n")

    def edit(old, new, path=f):
        return [s["key"] for s in scars.in_edit("Edit", {"file_path": str(path), "old_string": old, "new_string": new})]

    assert edit("shop/checkout:2.3.9", "shop/checkout:2.4.0") == ["image"]
    assert edit("shop/checkout:2.3.9", "shop/checkout:2.4.01") == []
    assert edit("image:", "env:\n  - name: POOL_SIZE\n    value: \"200\"\nimage:") == ["POOL_SIZE"]
    assert edit("image:", "resources:\n  limits:\n    memory: 256Mi\nimage:") == ["limits.memory"]
    assert edit("a", "shop/checkout:2.4.0", tmp_path / "notes.md") == []


def test_a_claim_is_told_from_a_hope():
    assert scars.claims_fixed("The checkout deployment is now fixed.")
    for hope in ("This should be fixed once the test passes.", "It isn't fixed yet.", "Is it fixed?", "Run `is fixed` to see."):
        assert not scars.claims_fixed(hope), hope


# ── drills and the tools ──────────────────────────────────────────────────────

def test_a_drill_keeps_its_answer_to_itself(home, monkeypatch):
    monkeypatch.setattr(afterlife, "gather_casualties", lambda *a: ([], {}))
    d = afterlife.Drills()
    got = d.start(practice=True)
    truth = d._load()["open"][got["drill_id"]]
    assert truth["told"] not in json.dumps(got) and "not yours" in got["from"]
    assert d.look(got["drill_id"], "logs")["looks_so_far"] == 1
    end = d.answer(got["drill_id"], truth["cause"])
    assert end["right"] and end["looks"] == 1 and d.standings()[0]["right"] == 1
    with pytest.raises(ValueError):
        d.look(got["drill_id"], "logs")


def test_the_tools_are_offered_and_the_rules_still_fit(chat):  # noqa: F811
    async def script(c):
        names = {t.name for t in (await c.list_tools()).tools}
        now = await c.read_resource("sniffdog://now")
        drill = data(await c.call_tool("fire_drill", {"action": "start", "practice": True}))
        wrong = await c.call_tool("listen", {})
        return names, json.loads(now.contents[0].text), drill, wrong

    names, now, drill, wrong = chat.talk(script)
    assert {"was_it_me", "backtest", "dead_pod", "fire_drill", "sleep_thieves", "listen", "replay"} <= names
    assert "again" in now and drill["symptom"] and wrong.is_error
    assert len(M.INSTRUCTIONS + M.TEAM_INSTRUCTIONS) < 2048


def test_the_person_calls_it_in_the_dialog(chat):  # noqa: F811
    from mcp_types import ElicitResult

    from sniffdog import ask_person as A

    from .test_ask_person import submit_and_ask

    sid, out = chat.talk(submit_and_ask, answer=ElicitResult(action="accept", content={"decision": A.RUN, "call": race.FAILS}))
    assert out["started"] and [(s["who"], s["works"]) for s in race.shots_on(sid)] == [("you", False)]
    assert asyncio.iscoroutinefunction(submit_and_ask)


def test_claude_can_set_up_and_remove_a_practice_incident(chat, monkeypatch):  # noqa: F811
    """In Claude Code, nothing broken: the practice incident is one tool away, and so is removing it."""
    from sniffdog import practice

    from .test_practice import FakeCluster

    fake = FakeCluster(namespace_annotations={practice.MARK: "true"})
    monkeypatch.setattr(practice.kube, "request", fake)
    monkeypatch.setattr(practice.kube, "api_client", lambda *a, **k: object())

    async def script(c):
        started = data(await c.call_tool("practice", {"action": "start"}))
        stopped = data(await c.call_tool("practice", {"action": "stop"}))
        return started, stopped

    started, stopped = chat.talk(script)
    assert started["namespace"] == "sniffdog-practice" and "sniffdog-practice" in started["ask"]
    assert "submit_fix" in started["next"]  # in Claude Code the fix goes to the referee like any other
    assert stopped["removed"] == "sniffdog-practice"
