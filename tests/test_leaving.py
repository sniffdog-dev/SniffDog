"""`sniffdog bye`: can I log off, and was that right? (sniffdog/leaving.py)"""

import datetime as dt
import io
import json
import time

import pytest
from typer.testing import CliRunner

from sniffdog import backends, cli, hello, kit, leaving
from sniffdog.ui import make_console

from .test_adaptive_memory import memory  # noqa: F401  (a fixture)
from .test_held import shipped  # noqa: F401  (a fixture)
from .test_hello import desk  # noqa: F401  (a fixture)
from .test_real_screens import cluster  # noqa: F401  (a fixture)

FRIDAY = dt.datetime(2026, 12, 18, 17, 4).timestamp()
MONDAY = dt.datetime(2026, 12, 21, 9, 0).timestamp()


def brief(findings=(), casualties=(), heading=(), notes=(), prometheus=True, fixes=(), checked=80):
    return {"cluster": {"findings": list(findings), "checked": {"dns": checked}, "not_checked": []}, "casualties": list(casualties),
            "heading": list(heading), "totals": {"workloads": 12, "restarts": 0}, "notes": list(notes), "fixes": list(fixes),
            "sources": {"prometheus": prometheus}}


def finding(severity, title="Cluster DNS is down"):
    return {"check": "dns", "ref": "kube-system/deployment/coredns", "severity": severity, "title": title, "cause": "no memory",
            "next_step": "raise it", "command": "", "also": [], "area": "dns", "evidence": []}


def death(ref="shop/cart", deaths=3, last=FRIDAY - 7200, **kw):
    return {"ref": ref, "cause": "OOMKilled", "headline": f"OOMKilled {deaths} times", "still_dying": False, "deaths": deaths,
            "first": last and last - 600, "last": last, "next_step": f"sniffdog tune {ref}", "next_note": "", "message": "", "change": {}, **kw}


def heading(earliest, at, ref="shop/cart", kind="memory"):
    return {"ref": ref, "kind": kind, "earliest": earliest, "at": at, "latest": None, "limit": 512, "unit": "Mi", "slope_per_hour": 9,
            "next_step": "sniffdog tune shop/cart", "next_note": "it needs more room"}


def judge(b, now=FRIDAY, until=MONDAY, **kw):
    return leaving.judge(b, now, until, **kw)


def screen(a):
    out = io.StringIO()
    leaving.show(make_console(file=out, width=140), a)
    return out.getvalue()


# ── until when ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("now, text, back", [
    ((2026, 12, 18, 17, 4), "", (2026, 12, 21, 9, 0)),  # Friday: Monday
    ((2026, 12, 16, 17, 4), "", (2026, 12, 17, 9, 0)),
    ((2026, 12, 17, 2, 30), "", (2026, 12, 17, 9, 0)),  # up at night: this morning
    ((2026, 12, 17, 8, 0), "", (2026, 12, 18, 9, 0)),  # nobody leaves for an hour
    ((2026, 12, 16, 17, 4), "07:30", (2026, 12, 17, 7, 30)),
    ((2026, 12, 18, 17, 4), "19:00", (2026, 12, 18, 19, 0)),
    ((2026, 12, 18, 17, 4), "14h", (2026, 12, 19, 7, 4)),
])
def test_when_you_are_back(now, text, back):
    assert leaving.back_at(dt.datetime(*now).timestamp(), text) == dt.datetime(*back).timestamp()


@pytest.mark.parametrize("text", ["25:00", "soon", "9:9:9", "1m"])
def test_a_time_that_cannot_be_read_is_said(text):
    with pytest.raises(ValueError):
        leaving.back_at(FRIDAY, text)


# ── the answer ───────────────────────────────────────────────────────────────

def test_a_quiet_cluster_lets_you_go_and_says_how_far_it_could_see():
    a = judge(brief())
    assert a["answer"] == "go" and a["sentence"] == "Go. Nothing I can see needs you before Monday 09:00."
    assert a["unseen"] == ["The memory forecast reaches Saturday 01:04, not Monday 09:00."]
    assert "says whether this was right" in screen(a)


def test_without_metrics_it_says_that_nothing_was_forecast_and_promises_no_check():
    a = judge(brief(prometheus=False))
    assert a["answer"] == "go" and "no Prometheus" in a["unseen"][0] and "was right" not in screen(a)


def test_something_broken_now_keeps_you():
    a = judge(brief([finding("broken")]))
    assert a["answer"] == "stay" and a["sentence"] == "Not yet. One thing will not wait until Monday 09:00." and "DNS is down" in screen(a)


def test_a_limit_reached_before_you_are_back_keeps_you_and_a_later_one_does_not():
    night = FRIDAY + 6 * 3600
    a = judge(brief(heading=[heading(night, night + 3600)]))
    assert a["answer"] == "stay" and a["stay"][0]["title"] == "shop/cart will reach its memory limit around Saturday 00:04"
    maybe = judge(brief(heading=[heading(MONDAY - 3600, MONDAY + 86400, kind="volume")]))
    assert "may reach the end of its volume" in maybe["stay"][0]["title"]
    assert judge(brief(heading=[heading(MONDAY + 3600, MONDAY + 7200)]))["answer"] == "go"


def test_a_change_of_a_few_minutes_ago_asks_for_time():
    change = {"namespace": "shop", "deployment": "checkout", "at": FRIDAY - 480, "words": ["image v41 → v42"]}
    a = judge(brief(), changed=[change])
    assert a["answer"] == "wait" and a["sentence"] == "Give it until 17:26. shop/checkout changed 8 minutes ago." and "v42" in screen(a)
    assert judge(brief(), changed=[{**change, "at": FRIDAY - 1900}])["answer"] == "go"


def test_what_could_not_be_read_is_never_a_go():
    for b in (brief(notes=["no permission to read shop"]), brief(checked=0), {**brief(), "cluster": {"error": "timed out"}}):
        a = judge(b)
        assert a["answer"] == "unsure" and "could not be read" in a["sentence"], a
    assert judge(brief([finding("broken")], notes=["no permission to read shop"]))["answer"] == "stay"  # what is known still counts


def without(checks, why="no permission", kind="nodes", ran=61):
    """A brief of which some checks could not be made."""
    b = brief(checked=ran)
    b["cluster"]["not_checked"] = [{"check": f"c{i}", "area": "nodes", "why": f"{kind}: {why}", "unread": {kind: why}} for i in range(checks)]
    return b


def test_a_go_says_what_it_could_not_see():
    """Many people may not read nodes, and never will: they get an answer, and are told how far it reaches."""
    a = judge(without(19))
    assert a["answer"] == "go" and a["sentence"].startswith("Go, as far as I can see. Nothing in the part I could read")
    assert a["unseen"][0] == "19 of 80 checks could not be made: your account may not read nodes."


@pytest.mark.parametrize("b", [
    without(3, why="the API server said 503"),  # what answers every day does not answer now
    without(2, why="no answer in time", kind="deployments"), without(1, kind="pods"),  # the workloads themselves
    without(41, ran=39)])  # less was seen than not
def test_too_little_seen_is_no_go(b):
    a = judge(b)
    assert a["answer"] == "unsure" and "could not be read" in a["sentence"] and "checks could not be made" in a["unseen"][0]


def test_what_a_cluster_does_not_have_is_not_missed():
    old = without(5, why="this cluster does not have it", kind="gateways")
    old["cluster"]["not_checked"].append({"check": "x", "area": "nodes", "why": "needs Prometheus"})
    assert judge(old)["sentence"].startswith("Go. Nothing I can see")


def test_a_service_that_kept_dying_today_is_named_unless_it_was_changed_since():
    a = judge(brief(casualties=[death()]))
    assert a["answer"] == "go" and a["sentence"] == "You can go, but shop/cart may call you back." and "tune shop/cart" in screen(a)
    fixed = {"namespace": "shop", "deployment": "cart", "at": FRIDAY - 3600, "words": []}
    assert judge(brief(casualties=[death()]), changed=[fixed])["again"] == []
    assert judge(brief(casualties=[death(deaths=1)]))["again"] == []
    assert "in the last day, and no new version since" in screen(a)


def test_it_does_not_say_that_nothing_changed_when_it_does_not_know():
    new = {"namespace": "shop", "deployment": "cart", "at": FRIDAY - 3600, "words": []}
    for c in (death(last=None, first=None), death(kind="StatefulSet")):
        said = screen(judge(brief(casualties=[c]), changed=[new] if not c["last"] else []))
        assert "shop/cart  OOMKilled 3 times in the last day\n" in said and "no new version" not in said, said


def test_a_change_that_was_put_back_is_told_as_such_and_each_service_once():
    def version(name, rev, minutes, image):
        return {"metadata": {"namespace": "shop", "name": f"cart-{name}", "annotations": {"deployment.kubernetes.io/revision": str(rev)},
                             "creationTimestamp": dt.datetime.fromtimestamp(FRIDAY - 60 * minutes, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                             "ownerReferences": [{"kind": "Deployment", "name": "cart"}]},
                "spec": {"template": {"spec": {"containers": [{"name": "app", "image": image}]}}}}

    class Seen:
        replicasets = [version("aaa", 3, 25, "cart:1"), version("bbb", 2, 5, "cart:2")]

    a = leaving.answer(brief(), Seen, FRIDAY, MONDAY)
    assert a["answer"] == "wait" and [f["ref"] for f in a["fresh"]] == ["shop/cart"] and a["fresh"][0]["words"][-1] == "put back since"
    Seen.replicasets = [version("aaa", 1, 25, "cart:1"), version("bbb", 2, 5, "cart:2")]
    assert "put back since" not in leaving.answer(brief(), Seen, FRIDAY, MONDAY)["fresh"][0]["words"]


def test_what_happens_while_you_are_away():
    timers = [{"id": "ab12", "left": 1200, "cluster_timer": True, "changes": [{"name": "checkout", "words": ["memory 1Gi"]}]},
              {"id": "cd34", "left": 1200, "cluster_timer": False, "changes": [{"name": "web", "words": ["image v3"]}]}]
    said = screen(judge(brief(), timers=timers, test={"workload": "shop/cart"}))
    assert "checkout: memory 1Gi is undone at 17:24 unless you keep it" in said and "sniffdog try keep ab12" in said
    assert "if the terminal it was made in stays open" in said and "the test on shop/cart goes on" in said
    assert "goes on" not in screen(judge(brief(), test={"workload": "shop/cart", "ended": 1}))


def test_a_risk_that_can_wait_is_told_but_does_not_keep_you():
    a = judge(brief([finding("at_risk", "A certificate ends in 12 days")]))
    assert a["answer"] == "go" and "it can wait: A certificate ends in 12 days" in screen(a)


# ── was it right? ────────────────────────────────────────────────────────────

@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "HOME", tmp_path)
    return tmp_path


def test_it_says_when_it_was_right_and_counts(home):
    for n in (1, 2):
        leaving.said("prod", judge(brief()), FRIDAY)
        v = leaving.verdict("prod", brief(), MONDAY)
        assert v["right"] and v["sentence"] == "On Friday at 17:04 I said you could go. Nothing needed you while you were away."
        assert v["count"] == ("" if n == 1 else "right 2 of 2 times")
        assert leaving.verdict("prod", brief(), MONDAY) is None  # told once


def test_it_says_when_it_was_wrong(home):
    leaving.said("prod", judge(brief()), FRIDAY)
    v = leaving.verdict("prod", brief(casualties=[death(last=FRIDAY + 9 * 3600), death("shop/old", last=FRIDAY - 60)]), MONDAY)
    assert not v["right"] and v["sentence"].endswith("I was wrong: shop/cart OOMKilled 3 times.")


def test_a_death_without_a_time_is_neither_right_nor_wrong(home):
    leaving.said("prod", judge(brief()), FRIDAY)
    assert leaving.verdict("prod", brief(casualties=[death(last=None)]), MONDAY) is None
    assert leaving.verdict("prod", brief(), MONDAY)["right"]  # known at the next look


def test_what_it_warned_about_is_not_counted_as_wrong(home):
    leaving.said("prod", judge(brief(casualties=[death()])), FRIDAY)
    v = leaving.verdict("prod", brief(casualties=[death(last=FRIDAY + 9 * 3600)]), MONDAY)
    assert v["right"] and "Nothing else needed you" in v["sentence"]


def test_only_a_go_that_can_be_checked_is_held_against_it(home):
    for a in (judge(brief([finding("broken")])), judge(brief(prometheus=False))):
        leaving.said("prod", a, FRIDAY)
        assert leaving.verdict("prod", brief(), MONDAY) is None
    leaving.said("prod", judge(brief()), FRIDAY)
    assert leaving.verdict("prod", brief(), FRIDAY + 3600) is None  # not away yet
    assert leaving.verdict("prod", brief(prometheus=False), MONDAY) is None  # can't be known now
    assert leaving.verdict("staging", brief(), MONDAY) is None
    assert leaving.verdict("prod", brief(), MONDAY) is not None
    leaving.said("prod", judge(brief()), FRIDAY)
    assert leaving.verdict("prod", brief(), FRIDAY + 9 * 86400) is None  # nobody can say after nine days


def test_the_file_names_no_cluster_and_no_service(home):
    leaving.said("prod", judge(brief(casualties=[death()])), FRIDAY)
    kept = (home / "bye.json").read_text(encoding="utf-8")
    assert json.loads(kept) and not any(w in kept for w in ("prod", "shop", "cart"))
    (home / "bye.json").write_text("[broken", encoding="utf-8")
    assert leaving.verdict("prod", brief(), MONDAY) is None


def test_the_morning_look_reaches_back_to_when_you_left(home):
    assert leaving.look_back("prod", 86400, MONDAY) == 86400
    leaving.said("prod", judge(brief()), FRIDAY)
    assert leaving.look_back("prod", 86400, MONDAY) == MONDAY - FRIDAY + 600


# ── where people meet it ─────────────────────────────────────────────────────

def test_from_the_first_screen_to_the_next_morning(desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(leaving, "EVENING", 0)
    out = desk.go(brief(), "bye")
    assert "can I log off?" in out and "Go. Nothing I can see needs you before" in out and desk.chats == []
    later = time.time() + 14 * 3600
    monkeypatch.setattr(hello.time, "time", lambda: later)
    assert "I said you could go. Nothing needed you while you were away." in desk.go(brief(), "q")
    assert "I said you could go" not in desk.go(brief(), "q")


def test_it_is_not_offered_in_the_morning_but_always_answers(desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(leaving, "EVENING", 24)
    out = desk.go(brief(), "Can I go home?")
    assert "can I log off?" not in out and "Go. Nothing" in out


def test_the_command_for_real(cluster, home):  # noqa: F811
    shown = CliRunner().invoke(cli.app, ["bye"], env={"COLUMNS": "160"})
    assert shown.exit_code == 0 and "Not yet." in shown.output and "shop/cart" in shown.output, shown.output
    data = json.loads(CliRunner().invoke(cli.app, ["bye", "--json"]).stdout)
    assert data["answer"] == "stay" and "shop/cart" in data["stay"][0]["title"]
    wrong = CliRunner().invoke(cli.app, ["bye", "--until", "soon"])
    assert wrong.exit_code == 2 and "07:30" in wrong.output


def test_the_same_answer_for_agents(cluster, home):  # noqa: F811
    from sniffdog import look

    a = look.can_i_leave("14h")
    assert a["answer"] == "stay" and "shop/cart" in a["will_not_wait"][0]["title"] and not (home / "bye.json").exists()
