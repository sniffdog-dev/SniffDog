"""Did the fix hold when it mattered? Judged on the traffic the service died in, not on a quiet hour and not on hope."""

import json
import time

import pytest

from backend.harness.prometheus import DEFAULT_QUERIES
from sniffdog import held

from .test_adaptive_memory import MORE, finished, memory  # noqa: F401  (memory is a fixture)

MIN = 60.0


def day(minutes, base, rushes):
    """Traffic per minute: ``base``, and for each (from, to, level) that level."""
    out = [float(base)] * minutes
    for start, end, level in rushes:
        out[start:end] = [float(level)] * (end - start)
    return out


def judge(before, deaths, after, later=()):
    """``before``/``after``: traffic per minute around the moment it shipped; deaths and later: minutes of a restart in each."""
    return held.judge(before, [i * MIN for i in deaths], after, [i * MIN for i in later], MIN)


RUSH = day(240, 20, [(100, 115, 200), (200, 215, 180)])  # it died in both


def test_as_much_traffic_as_it_died_in_and_no_restart_is_proof():
    r = judge(RUSH, [105, 205], day(200, 20, [(60, 75, 195)]))
    assert r["state"] == "held" and r["reached_pct"] == 98


def test_a_quiet_day_proves_nothing_and_says_how_far_it_got():
    r = judge(RUSH, [105, 205], day(1000, 20, [(60, 75, 120)]))
    assert r["state"] == "waiting" and r["reached_pct"] == 60


def test_a_single_reading_is_not_a_rush():
    assert judge(RUSH, [105, 205], day(200, 20, [(60, 61, 300)]))["state"] == "waiting"


def test_a_rush_that_is_still_going_on_is_not_over():
    assert judge(RUSH, [105, 205], day(64, 20, [(60, 64, 250)]))["state"] == "waiting"


def test_a_restart_after_it_shipped_means_it_did_not_hold():
    assert judge(RUSH, [105, 205], day(200, 20, [(60, 75, 195)]), [66])["state"] == "back"


def test_a_leak_has_to_be_outlived_not_only_the_traffic():
    # it died every 100 minutes whatever the traffic was: an hour without a death says nothing
    flat = [50.0] * 400
    assert judge(flat, [100, 200, 300], [50.0] * 60)["state"] == "waiting"
    assert judge(flat, [100, 200, 300], [50.0] * 200)["state"] == "held"


def test_without_traffic_or_without_a_death_there_is_nothing_to_compare():
    assert judge([None] * 240, [105], [None] * 200)["state"] == "unknown"
    assert judge(RUSH, [], RUSH)["state"] == "unknown"


def test_the_rush_it_died_in_counts_even_when_dying_ended_the_traffic():
    before = day(240, 20, [(100, 106, 200)])  # the pods died at 107: the traffic had already gone
    assert judge(before, [107], day(200, 20, [(60, 75, 50)]))["reached_pct"] == 25


def test_a_slow_death_in_a_long_rush_is_not_judged_by_a_short_one():
    slow = day(400, 20, [(100, 200, 200)])  # it stood the rush for 90 minutes before it died
    assert judge(slow, [190], day(300, 20, [(60, 80, 200)]))["state"] == "waiting"
    assert judge(slow, [190], day(400, 20, [(60, 220, 200)]))["state"] == "held"


# a rush that kills within seconds takes its own record with it: all that is left is the quiet traffic around it

QUIET = [4.0] * 240
CRASHED = [200, 201, 203, 206]  # one rush, four restarts


def test_ten_quiet_minutes_are_not_a_rush_survived():
    r = judge(QUIET, CRASHED, [4.0] * 12)
    assert r["state"] == "waiting" and r["by"] == "time" and r["reached_pct"] == 100


def test_with_nothing_else_to_go_by_it_has_to_run_a_full_day():
    assert judge(QUIET, CRASHED, [4.0] * 1400)["state"] == "waiting"
    assert judge(QUIET, CRASHED, [4.0] * 1441)["state"] == "held"


def test_a_bigger_rush_than_ever_recorded_is_proof_whatever_the_old_one_looked_like():
    r = judge(QUIET, CRASHED, day(60, 4, [(30, 33, 40)]))
    assert r["state"] == "held" and r["by"] == "a bigger rush" and r["times"] == 10
    assert judge(QUIET, CRASHED, day(60, 4, [(30, 31, 40)]))["state"] == "waiting"  # one odd reading


def test_the_usual_busy_hour_is_not_a_bigger_rush():
    before = day(1440, 4, [(600, 720, 12)])  # it is this busy every day, and it died at night
    assert judge(before, [200, 201, 203], day(700, 4, [(600, 700, 12)]))["state"] == "waiting"


# ── from the metrics of a cluster ────────────────────────────────────────────

class Prom:
    """What Prometheus would answer: restarts per pod, requests, memory and limit, by the minute."""

    def __init__(self, shipped, after_level=200.0, dies_again=False, requests=True, memory=lambda since: 214.0, reason=""):
        self.shipped, self.level, self.dies_again, self.requests, self.asked = shipped, after_level, dies_again, requests, []
        self.memory, self.reason = memory, reason

    def _load(self, t):
        since = t - self.shipped
        if since < 0:
            return 200.0 if -3600 <= since < -2700 else 20.0
        return self.level if 1800 <= since < 2700 else 20.0

    def query_for(self, entity, metric):
        namespace, name = entity.split("/")[1:]
        return DEFAULT_QUERIES[metric].replace("$namespace", namespace).replace("$deployment", name)

    def range_all(self, q, start, end, step, timeout=60):
        self.asked.append(q)
        times = [start + i * step for i in range(int(round((end - start) / step)) + 1)]
        if "restarts_total" in q:
            again = self.shipped + 2000 if self.dies_again else float("inf")
            old = [({"pod": "checkout-a-1"}, [None if t > self.shipped else float(t > self.shipped - 3300) for t in times])]
            return old + [({"pod": "checkout-b-1"}, [None if t < self.shipped else float(t > again) for t in times])]
        if "http_requests_total" in q:
            return [({}, [self._load(t) for t in times])] if self.requests else []
        if "network_receive" in q:
            return [({}, [self._load(t) * 1000 for t in times])]
        if "terminated_reason" in q:
            old = [({"pod": "checkout-a-1", "reason": "OOMKilled"}, [1.0 for _ in times])]
            return old + [({"pod": "checkout-b-1", "reason": self.reason}, [1.0 for _ in times])] if self.reason else []
        if "working_set" in q:
            return [({}, [self.memory(t - self.shipped) / (512 if "/ on" in q else 1) for t in times])]
        return [({}, [512.0 for _ in times])] if "resource_limits" in q else []


@pytest.fixture()
def shipped(memory, tmp_path, monkeypatch):  # noqa: F811
    from backend.harness import journal

    monkeypatch.setattr(journal, "path", lambda: tmp_path / "journal.sqlite3", raising=False)
    at = time.time() - 2 * 3600
    finished(memory, "a", MORE, "confirmed", days=0.1, promotion="applied")
    journal.write("referee.shipped", "shipped: memory limit", ref="sub_a", namespace="shop", workload="checkout",
                  detail={"metric": "memory_usage"}, at=at)
    return at


def test_a_fix_that_held_is_kept_with_the_fix_and_new_until_a_person_was_told(shipped, memory):  # noqa: F811
    [r] = held.check(Prom(shipped))
    assert r["state"] == "held" and r["new"] and r["ref"] == "shop/checkout" and r["id"] == "sub_a"
    assert "as much traffic as when it ran out of memory" in r["sentence"] and "214 of 512" in r["sentence"]
    assert memory.get_attempt("a").detail["held"]["sentence"] == r["sentence"]
    prom = Prom(shipped)
    [again] = held.check(prom)
    assert again["state"] == "held" and again["new"] and prom.asked == []  # nothing is measured twice
    held.told([again])
    assert not held.check(prom)[0]["new"] and held.check(None)[0]["sentence"] == r["sentence"]


def test_how_it_went_is_in_the_history_once(shipped):
    from backend.harness import journal

    for _ in range(2):
        held.check(Prom(shipped))
    rows = [r for r in journal._read_local(0, None, None, None) if r["kind"] != "referee.shipped"]
    assert [(r["kind"], r["ref"]) for r in rows] == [("referee.held", "sub_a")] and "as much traffic" in rows[0]["words"]


def test_a_weak_proof_becomes_one_that_counts(shipped, memory):  # noqa: F811
    from sniffdog import lessons

    assert "weak proof" in lessons.about([("shop", "checkout")], {"memory"})[0].text
    held.check(Prom(shipped))
    [it] = lessons.about([("shop", "checkout")], {"memory"})
    assert it.result == "held" and "held in production" in it.text and "weak" not in it.text


def test_a_fix_that_only_just_made_it_is_not_called_held(shipped):
    [r] = held.check(Prom(shipped, memory=lambda since: 490.0))
    assert r["state"] == "waiting" and "96% of its memory limit" in r["sentence"]


def test_memory_that_keeps_climbing_is_a_leak_that_got_more_time(shipped):
    [r] = held.check(Prom(shipped, memory=lambda since: 100 + since / 30))
    assert r["state"] == "waiting" and "still climbing" in r["sentence"]


def test_a_restart_for_another_reason_is_not_held_against_a_memory_fix(shipped):
    assert held.check(Prom(shipped, dies_again=True, reason="Error"))[0]["state"] == "held"
    assert held.check(None)[0]["state"] == "held"


def test_until_the_rush_comes_it_says_what_it_waits_for(shipped):
    [r] = held.check(Prom(shipped, after_level=120.0))
    assert r["state"] == "waiting" and "60%" in r["sentence"] and not r["new"]


def test_a_death_after_it_is_kept_as_a_fix_that_did_not_hold(shipped, memory):  # noqa: F811
    [r] = held.check(Prom(shipped, dies_again=True))
    assert r["state"] == "back" and "did not hold" in r["sentence"] and memory.get_attempt("a").recurred_count == 1


def test_the_pods_it_replaced_may_die_on_their_way_out(shipped):
    class Leaving(Prom):
        def range_all(self, q, start, end, step, timeout=60):
            got = super().range_all(q, start, end, step, timeout)
            if "restarts_total" in q and start >= self.shipped:
                n = len(got[0][1])
                got[0] = (got[0][0], [1.0, 1.0, 2.0] + [None] * (n - 3))
            return got

    assert held.check(Leaving(shipped))[0]["state"] == "held"


def test_network_traffic_stands_in_when_requests_are_not_measured(shipped):
    assert held.check(Prom(shipped, requests=False))[0]["state"] == "held"


def test_only_fixes_for_a_crash_are_judged_this_way(shipped, memory, monkeypatch):  # noqa: F811
    from backend.harness import journal

    journal.write("referee.shipped", "x", ref="sub_z", namespace="shop", workload="cart", detail={"metric": "p99_latency"})
    assert [r["ref"] for r in held.check(Prom(shipped))] == ["shop/checkout"]


def test_a_prometheus_that_fails_breaks_nothing(shipped):
    class Broken:
        def range_all(self, *a, **k):
            raise RuntimeError("no")

    assert held.check(Broken()) == [] and held.check(None) == []


def test_it_can_be_switched_off(shipped):
    from sniffdog import settings

    settings.put("held", "off")
    assert held.check(Prom(shipped)) == [] and not held.can_watch()


def test_a_fix_merged_as_a_pull_request_is_watched_too(memory, tmp_path, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from backend.harness import journal
    from sniffdog.backends import LocalBackend

    monkeypatch.setattr(journal, "path", lambda: tmp_path / "journal.sqlite3", raising=False)
    finished(memory, "a", MORE, "confirmed", days=0.1, promotion="pr_opened")
    LocalBackend._record_merge(SimpleNamespace(memory=memory), "a")
    [row] = journal._read_local(0, None, None, None)
    assert (row["kind"], row["ref"], row["workload"]) == ("referee.shipped", "sub_a", "checkout")
    assert row["detail"]["metric"] == "memory_usage"


def test_a_fix_put_back_since_is_not_watched(shipped):
    from backend.harness import journal

    journal.write("referee.undone", "put back", ref="sub_a", namespace="shop", workload="checkout", detail={"metric": "memory_usage"})
    assert held.check(Prom(shipped)) == []


# ── where a person and a model hear of it ────────────────────────────────────

def test_the_first_screen_says_it_and_only_once(shipped):
    import io

    from sniffdog.hello import after_fixes
    from sniffdog.ui import make_console

    def said(rows):
        out = io.StringIO()
        after_fixes(make_console(file=out, width=140), rows)
        return out.getvalue()

    new = said(held.check(Prom(shipped)))
    assert "✓" in new and "shop/checkout" in new and "held" in new
    assert said(held.check(Prom(shipped))) == ""


def test_the_verdict_card_shows_what_happened_since():
    import io

    from sniffdog.ui import make_console, verdict_card

    out = io.StringIO()
    make_console(file=out, width=120).print(verdict_card({"submission_id": "sub_a", "words": "weak proof", "agent": "sniffdog",
                                                          "since_shipped": "held in production: as much traffic as when it ran out of memory"}))
    assert "since it shipped" in out.getvalue() and "held in production" in out.getvalue()


def test_after_shipping_the_model_is_told_who_watches():
    from sniffdog.agent import watched_by_sniffdog

    assert "do not ask" in watched_by_sniffdog({"promotion": "applied"}, "memory_usage", True)["next"]
    assert watched_by_sniffdog({"promotion": "applied"}, "memory_usage", False) == {"promotion": "applied"}  # nothing could watch
    assert watched_by_sniffdog({"promotion": "rolled_back"}, "memory_usage", True) == {"promotion": "rolled_back"}
    assert json.dumps(watched_by_sniffdog({"promotion": "applied"}, "p99_latency", True)) == '{"promotion": "applied"}'


class Raised(Prom):
    """The rush was over before it was recorded, and the fix raised the limit from 256Mi to 512Mi."""

    def _load(self, t):
        return 20.0

    def range_all(self, q, start, end, step, timeout=60):
        got = super().range_all(q, start, end, step, timeout)
        if "resource_limits" in q and "working_set" not in q:
            times = [start + i * step for i in range(len(got[0][1]))]
            return [({}, [512.0 if t >= self.shipped else 256.0 for t in times])]
        return got


def test_memory_that_stayed_below_where_it_used_to_die_proves_nothing(shipped):
    [r] = held.check(Raised(shipped, memory=lambda since: 211.0))
    assert r["state"] == "waiting" and "no higher than usual" in r["sentence"] and not r["new"]


def test_memory_past_the_old_limit_is_proof(shipped):
    [r] = held.check(Raised(shipped, memory=lambda since: 340.0 if 1800 <= since < 1900 else 200.0))
    assert r["state"] == "held" and "340Mi, more than the 256Mi it used to run out of" in r["sentence"]


def test_past_the_old_limit_with_hardly_any_room_left_is_not(shipped):
    [r] = held.check(Raised(shipped, memory=lambda since: 495.0))
    assert r["state"] == "waiting" and "97% of its memory limit" in r["sentence"]


def test_the_same_traffic_with_far_less_memory_is_not_the_same_rush(shipped):
    class Seen(Raised):
        _load = Prom._load

    [r] = held.check(Seen(shipped, memory=lambda since: 211.0))
    assert r["state"] == "waiting" and "only reached 211Mi, and it used to run out at 256Mi" in r["sentence"]
