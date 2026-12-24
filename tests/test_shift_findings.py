"""What a whole shift on a live shop showed: true findings with the wrong advice, and words that were out of date."""

import pytest

from backend.harness import casualties as C
from backend.harness import undo as U
from backend.harness.checks import base
from backend.harness.checks.base import Report, Snapshot
from sniffdog import brief_cli
from tests.test_checkup import _shown
from tests.test_try_timer import DEP, NS, World, set_image

KEY = "couldn't find key password in Secret shop/payments-db"


def config_error(message=KEY, **change):
    return C.Casualty("shop", "payments", causes={"ConfigError": 1}, deaths=1, still_dying=True, message=message,
                      pods=["payments-1"], first=1000.0, last=1000.0, change=change)


# ── advice ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("message,names", [
    (KEY, ("secret payments-db", "password")),
    ('secret "payments-db" not found', ("secret", "payments-db")),
    ('configmap "settings" not found', ("configmap", "settings")),
    ("couldn't find key LEVEL in ConfigMap shop/settings", ("configmap settings", "LEVEL")),
])
def test_a_missing_entry_after_a_plain_restart_is_added_not_rolled_back(message, names):
    command, note = C.next_step(config_error(message, words=["restarted"]))
    assert "rollout undo" not in command and all(n in command + " " + note for n in names)


def test_a_change_that_named_the_missing_entry_is_still_rolled_back():
    command, _ = C.next_step(config_error(words=["env DB_PASSWORD changed"]))
    assert "rollout undo" in command


@pytest.mark.parametrize("cause", ["Crash", "OOMKilled"])
def test_a_plain_restart_is_not_a_change_to_roll_back(cause):
    c = config_error(words=["restarted"])
    c.causes = {cause: 1}
    assert "rollout undo" not in C.next_step(c)[0]


def rolled_out(minutes_before, *words):
    return config_error(revision=4, minutes_before=minutes_before, words=list(words))


@pytest.mark.parametrize("change,blamed", [
    (rolled_out(0.05, "restarted"), False),  # somebody restarted it after the try
    (rolled_out(1.45, "image a → b"), True),  # the try itself made that revision
    (rolled_out(0.05, "image a → b"), True),  # the same change, and two clocks that disagree
    (config_error(), True),  # it changed something that makes no revision
])
def test_a_try_is_blamed_only_for_its_own_change(monkeypatch, change, blamed):
    from backend.harness import journal

    row = {"at": 1000.0 - 1.4 * 60, "ref": "ch_abc123", "kind": "try.kept", "words": "", "detail": {"words": ["image a → b"]}}
    monkeypatch.setattr(journal, "last_change_before", lambda *a: row)
    monkeypatch.setattr(journal, "read", lambda *a, **k: [row])
    assert bool(brief_cli.sniffdog_change(change)) is blamed


# ── words ────────────────────────────────────────────────────────────────────

@pytest.fixture()
def one_metric_check():
    saved = dict(base._CHECKS)
    base._CHECKS.clear()

    @base.check("network", metrics=("node_conntrack",))
    def conntrack(snap):
        return []

    yield
    base._CHECKS.clear()
    base._CHECKS.update(saved)


def test_a_connected_prometheus_is_not_asked_for(one_metric_check):
    why = base.run(Snapshot(metrics={"api_p99": []})).not_checked[0]["why"]
    assert why == base.NOT_MEASURED != base.NO_METRICS
    out = _shown(Report([], {"dns": 4}, [{"check": "a", "area": "network", "why": why}]))
    assert "need Prometheus" not in out and "1 has no data in your Prometheus" in out and "not checked: " not in out


def timer(monkeypatch, deadline, revert):
    from sniffdog import try_cli

    world = World(monkeypatch, DEP)
    changes = world.run(set_image("web:2"))
    if revert:
        set_image("web:1")(world.server)
    said = {}
    monkeypatch.setattr(try_cli, "NOW", lambda: 1000.0)
    monkeypatch.setattr(U, "timer_fired", lambda *a: "done" if revert else "running")
    monkeypatch.setattr(U, "disarm", lambda *a, **k: said.update(disarmed=True) or [])
    monkeypatch.setattr(try_cli, "_finish", lambda rec, status, reason, now: said.update(status=status) or rec)
    rec = {"id": "ch_abcd12", "status": U.ARMED, "deadline": deadline, "namespace": NS,
           "changes": [c.to_dict() for c in changes], "cluster_timer": {"armed": True}}
    return try_cli.reconcile(rec, lambda r: world.clients), said


def test_a_change_the_cluster_put_back_is_reported_at_once(monkeypatch):
    rec, said = timer(monkeypatch, deadline=995.0, revert=True)
    assert said.get("status") == U.EXPIRED and rec["reverted"] is True


def test_a_timer_that_is_just_due_is_left_to_do_its_work(monkeypatch):
    from sniffdog import try_cli

    rec, said = timer(monkeypatch, deadline=995.0, revert=False)
    assert said == {} and rec["status"] == U.ARMED
    assert try_cli._outcome_words(rec) == "time is up, being undone right now"


def test_before_the_deadline_nothing_is_concluded(monkeypatch):
    _, said = timer(monkeypatch, deadline=1060.0, revert=True)
    assert said == {}


def test_the_first_version_has_nothing_to_roll_back_to():
    c = config_error(revision=1, minutes_before=5.0, words=["first rollout of this Deployment"])
    c.causes, c.memory_limit_mi = {"OOMKilled": 5}, 256.0
    assert "sniffdog tune shop/payments" in C.next_step(c, metrics=True)[0]
    c.causes = {"RolloutStuck": 1}
    assert "rollout undo" not in C.next_step(c)[0]


# ── what killed it ───────────────────────────────────────────────────────────

def pod(name, restarts, reason, code, finished="2026-12-22T04:32:00Z"):
    last = {"terminated": {"reason": reason, "exitCode": code, "finishedAt": finished}}
    return {"metadata": {"namespace": "shop", "name": name, "labels": {}, "ownerReferences": [
                {"kind": "ReplicaSet", "name": name.rsplit("-", 1)[0], "controller": True}]},
            "spec": {"containers": [{"name": "app"}]},
            "status": {"phase": "Running", "startTime": "2026-12-22T04:00:00Z", "containerStatuses": [
                {"name": "app", "restartCount": restarts, "lastState": last, "state": {"running": {}}}]}}


class Prom:
    """What Prometheus kept: ``deaths`` per pod, as (minute, reason), from 04:00."""

    def __init__(self, deaths, lives=20):
        self.deaths, self.lives = deaths, lives

    def query(self, query, at=None):
        rows = []
        for name, seen in self.deaths.items():
            m = {"namespace": "shop", "pod": name, "container": "app"}
            if "last_terminated_reason" in query and "over_time" in query:
                rows += [{"metric": {**m, "reason": r}, "value": [0, "1"]} for r in {r for _, r in seen}]
            elif "restarts_total" in query and "[7d]" not in query:
                rows.append({"metric": m, "value": [0, str(len(seen))]})
        return rows

    def range(self, query, start, end, step):
        name = next(n for n in self.deaths if f'"{n}"' in query)
        out = []
        for i in range(int((end - start) / step) + 1):
            past = [r for minute, r in self.deaths[name] if START + minute * 60 <= start + i * step]
            out.append(float(bool(past) and past[-1] == "OOMKilled") if "reason" in query else float(len(past)))
        return out


    def range_all(self, query, start, end, step, timeout=60):
        """Scraped every 10 seconds from a pod's first death on, for as long as ``lives`` minutes."""
        out = []
        for name in (n for n in self.deaths if n in query):
            first = START + self.deaths[name][0][0] * 60 - 10
            scraped = [(t, sum(START + m * 60 <= t for m, _ in self.deaths[name])) for t in range(int(first), int(first + self.lives * 60), 10)]
            cells = [[n for t, n in scraped if start + (i - 1) * step < t <= start + i * step] for i in range(int((end - start) / step) + 1)]
            out.append(({"namespace": "shop", "pod": name, "container": "app"},
                        [(min(c) if "min_over_time" in query else max(c)) if c else None for c in cells]))
        return out


START = C.ts("2026-12-22T04:00:00Z")
NOW = START + 3600


def told(pods, deaths):
    ev = C.Evidence(pods=pods)
    if deaths:
        brief_cli._prom_evidence(Prom(deaths), ev, START - 3600, NOW)
    return next(c for c in sum(C.build(ev, START - 3600, NOW), []) if c.workload == "checkout")


MEMORY = [(10, "OOMKilled"), (12, "OOMKilled"), (14, "OOMKilled")]


def test_it_is_known_when_pods_died_that_are_gone():
    """A fix replaces the pods, and the API forgets them: whether it came before or after a death must not be lost."""
    c = told([pod("checkout-7c9f7d8b6f-xk2lp", 0, "", 0)], {"checkout-5d96745464-8tkrb": MEMORY})
    assert c.deaths == 3 and abs(c.first - (START + 600)) <= 60 and abs(c.last - (START + 840)) <= 60 and not c.still_dying


@pytest.mark.parametrize("at", [10.0, 10.2, 10.4, 10.6, 10.8])
def test_a_pod_that_lived_for_seconds_is_not_lost_between_two_readings(at):
    ev, key = C.Evidence(prom_restarts={("shop", "web-5d96745464-8tkrb", "app"): 1.0}), ("shop", "web-5d96745464-8tkrb", "app")
    day = START + 3600 - 86400  # a step is 43 seconds over a day, and this pod was seen for 24
    seen = brief_cli._when_the_gone_died(Prom({key[1]: [(at, "Error")]}, lives=0.4), ev, day, START + 3600)
    assert abs(seen[key][0] - (START + at * 60)) <= 60, seen


def test_a_server_that_restarted_does_not_hide_the_memory_kills():
    name = "checkout-5d96745464-8tkrb"
    c = told([pod(name, 4, "Unknown", 255)], {name: [*MEMORY, (32, "Unknown")]})
    assert c.causes == {"OOMKilled": 3, "Interrupted": 1} and c.deaths == 4
    assert c.cause == "OOMKilled" and "255" not in c.headline()


def test_a_pod_that_is_gone_keeps_what_killed_it():
    assert told([], {"checkout-5d96745464-8tkrb": MEMORY}).causes == {"OOMKilled": 3}


def test_a_real_crash_after_memory_kills_is_still_told():
    name = "checkout-5d96745464-8tkrb"
    c = told([pod(name, 5, "Error", 1)], {name: [*MEMORY, (20, "Error"), (32, "Error")]})
    assert c.causes == {"OOMKilled": 3, "Crash": 2} and "exit 1" in c.headline()


def test_a_container_its_node_cut_off_did_not_crash():
    c = told([pod("checkout-5d96745464-8tkrb", 1, "Unknown", 255)], None)
    assert c.headline() == "cut off when its node stopped once" and "crash" not in C.next_step(c)[0]
    assert "exit 255" in told([pod("checkout-5d96745464-8tkrb", 1, "Error", 255)], None).headline()  # its own exit code


def test_a_service_that_never_failed_has_an_error_rate():
    """Most client libraries create the 5xx series with the first error: until then the rate is 0, not unknown."""
    from backend.harness.prometheus import DEFAULT_QUERIES

    errors, _, everything = DEFAULT_QUERIES["error_rate"].partition(" / ")
    assert f"or 0 * {everything}" in errors


def test_the_story_reads_once(monkeypatch):
    from sniffdog import try_cli

    said = []
    monkeypatch.setattr(U, "finish", lambda *a: {})
    monkeypatch.setattr(try_cli, "_journal", lambda rec, kind, words: said.append(words))
    try_cli._finish({}, U.UNDONE, "undone with sniffdog try undo")
    assert said == ["undone with sniffdog try undo"]
