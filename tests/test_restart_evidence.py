"""A container that keeps dying soon after it starts is visibly failing even when, at the moment it is read, nothing is
"waiting": its restart history says so. On a copy that proves something only if the unchanged copy keeps dying."""

import pytest

from backend.harness import FixMemory, Outcome
from backend.harness.collab import Workspace
from backend.harness.health import assess, copy_cannot_show
from backend.harness.referee import Referee, Refused

from .test_resolved import broken, contract, harness, patch, run
from .test_review_fixes import stamp
from .test_rollback import submission


def restarted(pod, count, *, lived, ago):
    """A container running again after ``count`` restarts; its last run lasted ``lived`` and ended ``ago`` ago."""
    for c in pod["status"]["containerStatuses"]:
        c["restartCount"] = count
        c["lastState"] = {"terminated": {"reason": "Error", "exitCode": 1, "startedAt": stamp(ago + lived),
                                         "finishedAt": stamp(ago)}}


class Crasher:
    """Pods whose program is told to crash die ``every`` seconds after they start, at most ``times`` times, and are
    "running" whenever they are looked at. Those there before the change have already died ``before`` times."""

    def __init__(self, cluster, clock, *, every=45, before=9, times=10_000, crashes=None):
        self.clock, self.every, self.before, self.times = clock, every, before, times
        self.crashes = crashes or (lambda pod: "crash" in (pod["spec"]["containers"][0].get("args") or []))
        self.born: dict[str, float] = {}
        self.first: set[str] | None = None
        cluster.why_broken = lambda spec: None
        cluster.tick = self

    def __call__(self, pods):
        if self.first is None:
            self.first = {p["metadata"]["name"] for p in pods}
        for p in pods:
            if not self.crashes(p):
                continue
            name = p["metadata"]["name"]
            born = self.born.setdefault(name, self.clock())
            died = min(self.times, int((self.clock() - born) // self.every))
            count = died + (self.before if name in self.first else 0)
            if count:
                restarted(p, count, lived=self.every, ago=20 if name in self.first and not died else 5)


def crashing(**kw):
    cluster, mem = broken(image="shop/checkout:2.0", args=["crash"]), FixMemory()
    cluster.objects[("deployment", "shop", "checkout")]["metadata"]["generation"] = 1
    h = harness(cluster, mem)
    Crasher(cluster, h._clock, **kw)
    return cluster, mem, h


def args(cluster):
    return cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["args"]


def copy_test(h, mem, change=None):
    c = contract(mem, change or patch(args=["serve"]), source="agent")
    return run(h.execute(c.id, approved_by="alice"))


# ── what the restart history says ────────────────────────────────────────────

def pod_that(count, *, lived, ago=20, waiting=None):
    pod = {"metadata": {"name": "p"}, "status": {"containerStatuses": [
        {"name": "app", "ready": not waiting, "restartCount": count,
         "state": {"waiting": {"reason": waiting}} if waiting else {"running": {}}}]}}
    restarted(pod, count, lived=lived, ago=ago)
    return pod


def seen(pod):
    dep = {"metadata": {}, "spec": {"replicas": 1}, "status": {"updatedReplicas": 1, "replicas": 1,
                                                                "readyReplicas": 1, "availableReplicas": 1}}
    return assess(dep, [pod], [], now=__import__("time").time()).to_dict()


@pytest.mark.parametrize("pod,shown", [
    (lambda: pod_that(9, lived=5), True),  # made when the test runs: "just now" is long ago at the end of a long suite
    (lambda: pod_that(3, lived=45), True),
    (lambda: pod_that(1, lived=5), False),  # once is not a pattern
    (lambda: pod_that(9, lived=3000), False),  # a fresh copy would not get that far
    (lambda: pod_that(9, lived=5, ago=7200), False),  # long ago
], ids=["crash loop", "dies after 45s", "one restart", "dies after 50 minutes", "old restarts"])
def test_only_early_repeated_deaths_can_be_shown_on_a_copy(pod, shown):
    assert (copy_cannot_show(seen(pod()), restart=False) is None) is shown


def test_a_restart_without_times_says_nothing_about_how_long_it_ran():
    pod = pod_that(9, lived=5)
    del pod["status"]["containerStatuses"][0]["lastState"]["terminated"]["startedAt"]
    assert copy_cannot_show(seen(pod), restart=False)


# ── from submission to verdict ───────────────────────────────────────────────

@pytest.mark.parametrize("every,before", [(5, 9), (45, 3)], ids=["crash loop read between restarts",
                                                                 "a version that dies after 45s"])
def test_a_crash_fix_read_between_restarts_is_tested_on_a_copy(every, before):
    cluster, mem, h = crashing(every=every, before=before)
    ref = Referee(h, workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    r = run(ref.submit(submission(change=[{"container": "app", "args": ["serve"]}]), agent))
    assert r["status"] == "awaiting_approval" and r["verification"] == "causal", r
    out = run(ref.approve(r["submission_id"], "alice"))
    assert out["outcome"] == "confirmed" and out["tested_on_copy"] is True, out
    assert args(cluster) == ["crash"]  # the copy test leaves production alone


@pytest.mark.parametrize("times", [0, 1, 2], ids=["never dies", "dies once", "dies twice"])
def test_an_unchanged_copy_that_stops_dying_proves_nothing(times):
    cluster, mem, h = crashing()
    only_the_first = {}
    Crasher(cluster, h._clock, times=10_000)
    original = cluster.tick

    def copies_stop(pods):
        for p in pods:
            if p["metadata"]["labels"].get("sniffdog.io/arm") == "baseline":
                born = only_the_first.setdefault(p["metadata"]["name"], h._clock())
                died = min(times, int((h._clock() - born) // 45))
                if died:
                    restarted(p, died, lived=45, ago=5)
            else:
                original([p])

    cluster.tick = copies_stop
    report = copy_test(h, mem)
    assert report.outcome is Outcome.INCONCLUSIVE, report.detail
    assert args(cluster) == ["crash"]


def test_a_change_after_which_the_copy_still_dies_is_refuted():
    cluster, mem, h = crashing()
    report = copy_test(h, mem, patch(env={"X": "1"}))
    assert report.outcome is Outcome.REFUTED and args(cluster) == ["crash"], report.detail


def test_slow_restarts_are_still_refused_at_submit():
    cluster, mem, h = crashing(every=3000, before=4)
    ref = Referee(h, workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    with pytest.raises(Refused, match="copy"):
        run(ref.submit(submission(change=[{"container": "app", "args": ["serve"]}]), agent))


def test_a_crash_that_was_already_there_does_not_undo_the_fix():
    cluster, mem, h = crashing()
    fixed_at = []

    def slow_to_take(pods):  # right after the change the pods are still in back-off for a while
        for p in pods:
            if p["spec"]["containers"][0]["args"] != ["serve"]:
                restarted(p, 9, lived=45, ago=20)
                continue
            fixed_at.append(h._clock()) if not fixed_at else None
            if h._clock() - fixed_at[0] < 45:
                for c in p["status"]["containerStatuses"]:
                    c.update(ready=False, state={"waiting": {"reason": "CrashLoopBackOff"}})

    cluster.tick = slow_to_take
    c = contract(mem, patch(args=["serve"]))
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and args(cluster) == ["serve"], report.detail
