"""Every word of `sniffdog try` is true: "kept" when nothing can undo it any more, "armed in the cluster" when it has been shown to
work there, "nothing changed" when nothing did. Run through the program, against a stand-in cluster."""

import copy
import re
import subprocess
import time

import pytest
from typer.testing import CliRunner

from backend.harness import kube, reach
from backend.harness import undo as U
from backend.harness.parts import MARK
from sniffdog import cli, try_cli

from .test_try_timer import CM, DEP, NS, SVC, World, both, set_data, set_image

DELETE = 'cronjobs.batch "x" is forbidden: User "eve" cannot delete resource "cronjobs" in API group "batch" in the namespace "shop"'


class Scene:
    """A person at a terminal, a cluster and a clock."""

    def __init__(self, monkeypatch, tmp_path, *objects):
        self.world, self.mp = World(monkeypatch, *objects), monkeypatch
        self.now = 1_800_000_000.0
        self.command, self.will, self.code = set_image("web:2"), None, 0
        self.keys: list[str] = []  # what the person presses, one per look
        self.at = {}  # seconds after the start -> what happens then
        self.started = self.now
        monkeypatch.setenv("SNIFFDOG_USER", "rev")
        monkeypatch.setenv("SNIFFDOG_UNATTENDED_APPROVE", "1")
        monkeypatch.setattr("sniffdog.backends.HOME", str(tmp_path))
        monkeypatch.setattr(try_cli, "CLIENTS", lambda ctx: self.world.clients)
        monkeypatch.setattr(try_cli, "NOW", lambda: self.now)
        monkeypatch.setattr(try_cli, "SLEEP", self.sleep)
        monkeypatch.setattr(try_cli, "_metrics_for", lambda ctx: (None, ""))
        monkeypatch.setattr(try_cli.subprocess, "call", self.run)
        monkeypatch.setattr(U, "default_namespace", lambda ctx=None: NS)
        monkeypatch.setattr(kube, "can_i", lambda *a: True)
        monkeypatch.setattr(kube, "server_time", lambda api, timeout=None: self.now)
        monkeypatch.setattr(U, "not_let_in", lambda *a: "")
        monkeypatch.setattr(U.time, "time", lambda: self.now)
        monkeypatch.setattr(reach, "foresee", lambda *a, **k: self.will or reach.Reach(known=True, objects=[
            touched("Deployment", "web", version="apps/v1"), touched("ConfigMap", "cfg", version="v1"), touched("Service", "web", version="v1")]))
        monkeypatch.setattr(reach, "survey", lambda *a: {})

    def run(self, argv, env=None):
        self.command(self.world.server)
        return self.code

    def sleep(self, seconds):
        self.now += seconds
        for when in sorted(w for w in self.at if self.now - self.started >= w):
            self.at.pop(when)()

    def say(self, *args, input=None):
        out = CliRunner().invoke(cli.app, ["try", *args], input=input, env={"COLUMNS": "400", "TERM": "dumb"})
        if out.exception and not isinstance(out.exception, SystemExit):
            raise out.exception
        self.exit = out.exit_code
        said = re.sub(r"\b\d\d:\d\d \((\d\d:\d\d UTC)\)", r"\1", out.output)  # the time here comes first, and depends on the machine
        return re.sub(r"[ \t]+", " ", said)

    def go(self, *options, command=("kubectl", "set", "image", "deploy/web", "app=web:2")):
        return self.say(*options, "--", *command)

    def detach(self, *options):
        self.at[2] = lambda: self.world.made.rehearse(succeeded=1)
        out = self.go("--detach", "--for", "10m", *options)
        assert self.exit == 0, out
        return out

    @property
    def rec(self):
        (rec,) = U.all_records(5)
        return rec

    @property
    def image(self):
        return self.world.server.get("deployments", "web")["spec"]["template"]["spec"]["containers"][0]["image"]

    def crons(self):
        return self.world.made.names("cron_job")

    def refuse(self, *verbs, says=DELETE, status=403):
        self.world.made.refuse = lambda v, k, n: (status, says) if v in verbs and k == "cron_job" else None

    def fires(self):
        for name in self.crons():
            self.world.fire_one(name)


@pytest.fixture
def scene(monkeypatch, tmp_path):
    return Scene(monkeypatch, tmp_path, DEP, CM, SVC)


# ── armed in the cluster: only when it has shown that it works there ─────────

def test_it_is_called_armed_once_it_has_run_there(scene):
    out = scene.detach()
    assert "in the cluster: checking" in out and "armed in the cluster: reverts at 08:11 UTC unless you keep it, even if this terminal closes" in out
    assert out.index("checking") < out.index("armed in the cluster") and scene.rec["cluster_timer"]["armed"]


@pytest.mark.parametrize("over,says", [
    (dict(state={"waiting": {"reason": "ImagePullBackOff"}}), "can't be pulled there"),
    (dict(state={"terminated": {"exitCode": 1, "message": "dial tcp 10.96.0.1:443: i/o timeout"}}, failed=True), "i/o timeout"),
])
def test_when_it_can_not_run_there_the_terminal_says_so_and_stays(scene, over, says):
    scene.at[3] = lambda: scene.world.made.rehearse(**over)
    out = scene.go("--for", "5m")
    assert "armed in the cluster" not in out and says in out
    assert "in this terminal only" in out and "keep this terminal open" in out
    assert scene.image == "web:1" and scene.crons() == []  # it stayed, and undid it itself
    assert scene.rec["status"] == U.EXPIRED and scene.rec["reverted"]


def test_a_trial_run_that_somebody_cleared_away_proves_nothing_and_takes_nothing_away(scene):
    """The timer may well work: it stays, nobody is told that it does, and the terminal undoes it in time."""
    def cleared():
        (name,) = [n for n in scene.world.made.names("job") if n.endswith("-check")]
        scene.world.made._delete("job", name)

    scene.at[3], scene.at[30] = cleared, lambda: kept.append(scene.crons())
    kept: list = []
    out = scene.go("--for", "1m")
    assert "armed in the cluster" not in out and "its trial run there is gone" in out and len(kept[0]) == 1
    assert scene.image == "web:1" and scene.crons() == []


@pytest.mark.parametrize("edited", [True, False])
def test_a_trial_run_that_is_turned_down_is_judged_by_the_object(scene, edited):
    said = "The request is invalid: the server rejected our request due to an error in our request"

    def turned_down():
        if edited:
            set_image("theirs:3")(scene.world.server)
        scene.world.made.rehearse(state={"terminated": {"exitCode": 1, "message": said}})

    scene.at[3] = turned_down
    out = scene.go("--for", "1m")
    assert ("armed in the cluster" in out) == edited and ("it failed there" in out) != edited
    assert scene.image == ("theirs:3" if edited else "web:1")


def test_with_detach_it_stays_too_when_the_cluster_can_not_do_it(scene):
    scene.at[3] = lambda: scene.world.made.rehearse(state={"waiting": {"reason": "ErrImagePull"}})
    out = scene.go("--detach", "--for", "5m")
    assert "this terminal stays" in out and scene.image == "web:1"


def test_what_the_namespace_would_refuse_is_known_beforehand(scene, monkeypatch):
    no = 'the namespace would not let the undo\'s pod in: violates PodSecurity "restricted:latest"'
    monkeypatch.setattr(U, "not_let_in", lambda *a: no)
    out = scene.go("--detach")
    assert scene.exit == 1 and "Nothing was run" in out and "PodSecurity" in out and scene.image == "web:1"
    out = scene.go("--for", "1m")
    assert f"in this terminal only: reverts at 08:01 UTC while it stays open ({no})" in out and not scene.world.made.objects


def test_the_clusters_clock_counts(scene, monkeypatch):
    monkeypatch.setattr(kube, "server_time", lambda api, timeout=None: scene.now + 600)
    scene.detach()
    (name,) = scene.crons()
    assert scene.world.made.store[("cron_job", name)]["spec"]["schedule"] == U.cron_minute_after(scene.rec["deadline"] + 600)


# ── kept: only when nothing can undo it any more ─────────────────────────────

def test_kept_means_that_the_timer_is_gone(scene):
    scene.detach()
    out = scene.say("keep")
    assert "✓ kept" in out and "deployment/web stays as it is" in out and "gone from the cluster" in out and scene.exit == 0
    assert scene.crons() == [] and scene.rec["status"] == U.KEPT


@pytest.mark.parametrize("how", ["command", "key"])
def test_a_timer_that_can_not_be_removed_is_not_kept(scene, how, monkeypatch):
    if how == "command":
        scene.detach()
        scene.refuse("delete", "patch")
        out = scene.say("keep")
    else:
        scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
        scene.at[8] = lambda: scene.refuse("delete", "patch")
        out = press(scene, monkeypatch, "k", 10)
    assert "kept" not in out.replace("not kept", "") and scene.exit == 1
    assert "✗ not kept" in out and "is still armed in the cluster and puts deployment/web back at 08:11 UTC" in out
    assert "cannot delete resource" in out and f"kubectl -n shop delete cronjob {scene.crons()[0]}" in out
    assert scene.rec["status"] == U.ARMED
    assert "could not be removed" in scene.say()


def test_a_timer_that_can_only_be_switched_off_is_said_to_be_that(scene):
    scene.detach()
    scene.refuse("delete")
    out = scene.say("keep")
    assert "✓ kept" not in out and "stays as it is: its undo timer is switched off" in out and "could not be removed" in out
    assert f"kubectl -n shop delete cronjob {scene.crons()[0]}" in out and scene.rec["status"] == U.ARMED
    scene.now += 5000  # nothing happens at the deadline, and nothing untrue is said
    out = scene.say()
    assert "timer switched off" in out and scene.image == "web:2"
    scene.world.made.refuse = lambda *a: None  # somebody who may has removed it, or this account may now
    out = scene.say()
    assert scene.rec["status"] == U.KEPT and scene.crons() == []


def test_a_connection_that_breaks_while_keeping_is_not_kept(scene):
    scene.detach()

    def cut(v, k, n):
        raise ConnectionError("connection reset by peer")

    scene.world.made.refuse = cut
    out = scene.say("keep")
    assert "✗ not kept" in out and "connection reset by peer" in out and scene.rec["status"] == U.ARMED


def test_too_late_is_said_when_the_cluster_was_faster(scene):
    scene.detach()
    scene.now = scene.rec["deadline"] + 20
    scene.fires()
    out = scene.say("keep")
    assert scene.exit == 1 and "too late" in out and "✓ kept" not in out and "put deployment/web back" in out
    assert scene.rec["status"] == U.EXPIRED and scene.rec["reverted"]


def test_a_keep_during_the_undo_waits_and_tells_what_became_of_it(scene):
    scene.detach()
    (name,) = scene.crons()
    scene.now = scene.rec["deadline"] + 5
    scene.world.made.start(name)
    scene.at = {scene.now - scene.started + 10: lambda: scene.world.fire_one(name)}
    out = scene.say("keep")
    assert "undoing it right now" in out and "too late" in out and scene.image == "web:1"


def test_an_undo_that_hangs_is_not_cut_off_by_a_keep(scene):
    scene.detach()
    (name,) = scene.crons()
    scene.now = scene.rec["deadline"] + 5
    scene.world.made.start(name)
    out = scene.say("keep")
    assert "✗ not kept" in out and "began to undo it" in out and scene.crons() == [name] and scene.rec["status"] == U.ARMED


def test_what_went_back_already_is_told_apart_from_what_is_kept(scene):
    scene.command = lambda s: (set_image("web:2")(s), set_data(MODE="b")(s))
    scene.detach()
    scene.world.fire_one(scene.crons()[0])
    out = scene.say("keep")
    assert "✓ kept" in out and "configmap/cfg stays as it is" in out and "deployment/web had been put back" in out


def test_one_object_of_which_only_a_part_went_back(scene):
    """Its pods and their number are put back by two jobs; the person keeps it between the two."""
    scene.command = both
    scene.detach()
    scene.world.fire_one(next(n for n in scene.crons() if not n.endswith("replicas")))
    out = scene.say("keep")
    assert "✓ kept" in out and "deployment/web (replicas) stays as it is" in out
    assert "deployment/web (pod template) had been put back before that" in out


def test_kept_without_a_look_at_it_says_only_what_is_known(scene):
    scene.detach()

    def blind(api, path, **kw):
        raise ConnectionError("no route to host")

    scene.mp.setattr(kube, "get_json", blind)
    out = scene.say("keep")
    assert "✓ kept" in out and "nothing undoes deployment/web any more" in out and "could not be looked at" in out
    assert "stays as it is" not in out and scene.rec["status"] == U.KEPT


# ── u, + and leaving ─────────────────────────────────────────────────────────

def press(scene, monkeypatch, key, after):
    """The person presses a key at a real terminal."""
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)
    monkeypatch.setattr(try_cli, "read_key", lambda: key if after and scene.now - scene.started >= after and not pressed.append(1) and
                        len(pressed) == 1 else None)
    monkeypatch.setattr(try_cli.Keys, "__enter__", lambda self: self)
    monkeypatch.setattr(try_cli.Keys, "__exit__", lambda self, *a: None)
    pressed: list[int] = []
    return scene.go("--for", "10m")


def test_undone_while_its_timer_stays_says_what_that_timer_may_still_do(scene):
    scene.detach()
    scene.refuse("delete", "patch")
    out = scene.say("undo")
    assert scene.exit == 0 and scene.image == "web:1" and scene.rec["status"] == U.UNDONE
    assert "Its timer could not be removed from the cluster" in out and "if the same change is made again before 08:11 UTC" in out


def test_five_more_minutes_only_when_the_cluster_took_them(scene, monkeypatch):
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
    out = press(scene, monkeypatch, "+", 10)
    assert "now reverts at 08:16 UTC" in out and scene.rec["finished"] - scene.started >= 900


def test_a_timer_that_can_not_be_moved_keeps_its_time(scene, monkeypatch):
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
    scene.at[8] = lambda: scene.refuse("patch", says="cannot patch cronjobs")
    out = press(scene, monkeypatch, "+", 10)
    assert "no more time: it still reverts at 08:11 UTC" in out and "cannot patch cronjobs" in out and "+5m" not in out
    assert scene.rec["finished"] - scene.started < 700


def test_leaving_before_it_is_proven_waits_for_the_answer(scene, monkeypatch):
    scene.at[20] = lambda: scene.world.made.rehearse(succeeded=1)
    out = press(scene, monkeypatch, "q", 3)
    assert "a moment" in out and "is armed in the cluster" in out and scene.image == "web:2" and scene.rec["status"] == U.ARMED


def test_leaving_when_nothing_else_guards_it_undoes_it(scene, monkeypatch):
    scene.at[20] = lambda: scene.world.made.rehearse(state={"terminated": {"exitCode": 1, "message": "no route to host"}}, failed=True)
    out = press(scene, monkeypatch, "q", 3)
    assert "nothing else guards this change" in out and scene.image == "web:1" and scene.crons() == []


def test_leaving_when_somebody_has_removed_the_timer_undoes_it(scene, monkeypatch):
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
    scene.at[8] = lambda: [scene.world.made._delete("cron_job", n) for n in scene.crons()]
    out = press(scene, monkeypatch, "q", 12)
    assert "nothing else guards this change" in out and scene.image == "web:1"


def cut_off(scene, *methods):
    """Writes no longer reach the cluster."""
    real = kube.request

    def request(api, method, path, **kw):
        if method in methods:
            raise ConnectionError("no route to host")
        return real(api, method, path, **kw)

    scene.mp.setattr(kube, "request", request)
    return lambda: scene.mp.setattr(kube, "request", real)


def test_an_undo_that_does_not_get_through_leaves_the_timer_in_place(scene):
    scene.detach()
    back = cut_off(scene, "PUT")
    out = scene.say("undo")
    assert scene.exit == 1 and "not undone from here" in out and "no route to host" in out
    assert "the timer in the cluster is still there, and undoes it at 08:11 UTC" in out
    assert scene.crons() and scene.rec["status"] == U.ARMED and "cluster_does_it" not in scene.rec
    back()
    assert "undone" in scene.say("undo") and scene.exit == 0 and scene.image == "web:1" and scene.crons() == []


def test_a_timer_that_was_never_proven_is_not_promised(scene):
    scene.at[30] = lambda: cut_off(scene, "PUT")
    out = scene.go("--for", "1m")
    assert "the timer in the cluster is still there, and should undo it, though it has not shown there that it can, at 08:02 UTC" in out


def test_the_terminal_whose_connection_breaks_leaves_it_to_the_cluster(scene):
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
    scene.at[30] = lambda: cut_off(scene, "PUT")
    out = scene.go("--for", "1m")
    assert "not undone from here" in out and "the timer in the cluster is still there" in out and scene.exit == 1
    scene.now = scene.rec["deadline"] + 100
    scene.fires()
    assert "reverted at the deadline" in scene.say() and scene.image == "web:1"


def test_a_connection_that_breaks_right_after_the_command_is_given_time(scene, monkeypatch):
    real, broken = U.list_deployments, []

    def flaky(clients, ns):
        if scene.world.server.get("deployments", "web")["spec"]["template"]["spec"]["containers"][0]["image"] == "web:2" and len(broken) < 4:
            broken.append(1)
            raise ConnectionError("reset")
        return real(clients, ns)

    monkeypatch.setattr(U, "list_deployments", flaky)
    scene.go("--for", "1m")
    assert len(broken) == 4 and scene.image == "web:1"
    broken[:] = [1] * -1000
    monkeypatch.setattr(U, "list_deployments", lambda clients, ns: real(clients, ns) if scene.image == "web:1" else flaky_forever())
    out = scene.go("--for", "1m")
    assert "the command ran, and what it changed can't be read: there is no undo for it" in out and scene.exit == 1


def flaky_forever():
    raise ConnectionError("reset")


def closed(scene, breaks=False):
    """The window is closed, the SSH session drops, or a tool ends the program: nobody presses a key."""
    import signal

    def go():
        if breaks:
            scene.mp.setattr(try_cli._Screen, "real", property(lambda self: (_ for _ in ()).throw(OSError(5, "Input/output error"))),
                             raising=False)
        signal.raise_signal(signal.SIGTERM)

    return go


@pytest.mark.parametrize("breaks", [False, True], ids=["the screen is still there", "the screen is gone"])
def test_a_terminal_that_is_closed_undoes_what_only_it_guards(scene, breaks):
    scene.at[10] = closed(scene, breaks)
    out = scene.go("--no-cluster-timer")
    assert scene.image == "web:1" and scene.rec["status"] == U.UNDONE
    assert breaks or "nothing else guards this change" in out


def test_closing_it_during_the_undo_does_not_cut_the_undo_off(scene, monkeypatch):
    undo = U.undo_change

    def closes(*a, **k):
        closed(scene)()
        return undo(*a, **k)

    monkeypatch.setattr(U, "undo_change", closes)
    out = scene.go("--for", "1m", "--no-cluster-timer")
    assert "undone: time ran out" in out and scene.image == "web:1" and scene.rec["status"] == U.EXPIRED


def test_closing_it_while_it_waits_for_the_proof_undoes_it(scene, monkeypatch):
    scene.at[8] = closed(scene)
    out = press(scene, monkeypatch, "q", 3)
    assert "a moment" in out and "nothing else guards this change" in out and scene.image == "web:1" and scene.now - scene.started < 30


def test_a_terminal_that_is_closed_does_not_wait_for_a_proof(scene):
    scene.at[10] = closed(scene)
    scene.go()
    assert scene.image == "web:1" and scene.now - scene.started < 40 and scene.crons() == []


def test_a_terminal_that_is_closed_leaves_an_armed_timer_alone(scene):
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)
    scene.at[10] = closed(scene)
    out = scene.go()
    assert scene.image == "web:2" and scene.crons() and scene.rec["status"] == U.ARMED and "is armed in the cluster" in out


# ── after the deadline: the cluster is looked at before anything is said ─────

def late(scene, seconds):
    scene.detach()
    scene.now = scene.rec["deadline"] + seconds
    return scene


def test_an_undo_that_is_still_running_is_left_alone(scene):
    late(scene, 400).world.made.start(scene.crons()[0])
    out = scene.say()
    assert "being undone right now" in out and scene.crons() and scene.rec["status"] == U.ARMED
    scene.fires()
    assert "reverted at the deadline" in scene.say() and scene.rec["reverted"]


def test_an_undo_that_has_not_begun_yet_is_not_called_off(scene):
    out = late(scene, 200).say()
    assert "time is up, the cluster has not begun" in out and scene.crons() and scene.rec["status"] == U.ARMED


def test_an_undo_that_is_through_is_reported_at_once(scene):
    late(scene, 62)
    scene.fires()
    out = scene.say()
    assert "reverted at the deadline" in out and "on a timer" not in out


def test_an_undo_that_never_began_is_named_and_the_change_is_still_there(scene):
    out = late(scene, U.CATCH_UP + 200).say()
    assert "is still changed" in out and "the cluster never began the undo" in out and scene.rec["reverted"] is False
    assert "nothing was watching" not in out


def test_a_timer_that_somebody_removed_is_named(scene):
    late(scene, 200)
    for n in scene.crons():
        scene.world.made._delete("cron_job", n)
    assert "its timer is gone from the cluster" in scene.say()


def test_a_laptop_that_slept_past_the_deadline_undoes_nothing_blindly(scene):
    """The cluster put it back in time, and somebody made the change again since: that is not this terminal's to undo."""
    scene.at[2] = lambda: scene.world.made.rehearse(succeeded=1)

    def sleeps():
        scene.now = scene.started + 660
        scene.fires()
        set_image("web:2")(scene.world.server)
        scene.now += 7200

    scene.at[10] = sleeps
    out = scene.go("--for", "10m")
    assert scene.image == "web:2" and "undone: time ran out" not in out and "while this terminal was asleep" in out, out
    assert "somebody removed it, or made the change again after it was undone" in out


def test_what_is_still_changed_can_be_kept(scene):
    late(scene, U.CATCH_UP + 200).say()
    out = scene.say("keep", scene.rec["id"])
    assert "✓ kept" in out and scene.rec["status"] == U.KEPT


# ── a terminal that dies while arming ────────────────────────────────────────

@pytest.mark.parametrize("listed_in_time", [True, False])
@pytest.mark.parametrize("last", [0, 1, 4, 5, 6])
def test_a_terminal_that_dies_while_arming_leaves_a_record(scene, last, listed_in_time):
    class Killed(BaseException):
        pass

    made = iter(range(99))

    def die(verb, kind, name):
        if verb == "create" and next(made) == last or verb == "delete":
            raise Killed

    scene.world.made.refuse = die
    with pytest.raises(Killed):
        scene.go()
    scene.world.made.refuse = lambda *a: None
    assert scene.rec["status"] == U.ARMED and not scene.rec["cluster_timer"]["armed"]
    scene.mp.setattr(try_cli, "_terminal_gone", lambda rec: True)
    scene.now += 30
    whole = last == 6  # only its trial run is missing
    if listed_in_time:
        out = scene.say()
        assert ("closed before the timer in the cluster had been tried out" in out and "9:30 left" in out) == whole
        assert ("is still changed, and nothing undoes it any more: its terminal was closed while the timer was being made. Undo" in out) != whole
        assert bool(scene.world.made.objects) == whole
    scene.now = scene.rec["deadline"] + 70
    scene.fires()
    scene.now += 130
    out = scene.say()
    assert ("reverted at the deadline" in out) == whole and ("is still changed" in out) != whole
    assert "somebody removed it" not in out and not scene.world.made.objects
    assert scene.image == ("web:1" if whole else "web:2")


def test_a_timer_nobody_knows_was_made_is_looked_for_before_it_is_kept(scene):
    """The connection broke while the CronJob was being made: it may be there. "Kept" waits until somebody has looked."""
    from .test_try_end import loses_the_answer

    def cut():
        scene.world.made.refuse = lambda v, k, n: (_ for _ in ()).throw(ConnectionError("no route to host"))

    loses_the_answer(scene.world, "cron_job", cut)
    scene.at[20] = lambda: (_ for _ in ()).throw(KeyboardInterrupt)  # the terminal is closed by hand, and killed while it undoes
    scene.mp.setattr(U, "undo_change", lambda *a, **k: (_ for _ in ()).throw(SystemExit(9)))
    out = scene.go("--for", "10m")
    assert "in this terminal only" in out and scene.crons() and scene.rec["status"] == U.ARMED
    assert "✗ not kept" in scene.say("keep") and "no route to host" in scene.say("keep")
    scene.world.made.refuse = lambda *a: None
    assert "✓ kept" in scene.say("keep") and scene.crons() == []


class Team:
    """The team's server, as this machine sees it."""

    def __init__(self):
        self.sent: dict = {}

    def push_change(self, record):
        self.sent[record["id"]] = dict(record)

    def pull_change(self, change_id):
        return self.sent.get(change_id)

    def pull_changes(self, limit):
        return list(self.sent.values())


def test_a_teammate_who_keeps_it_in_the_last_second_is_heard(scene, monkeypatch):
    """This terminal asks the server only now and then, but always before it undoes something."""
    team = Team()
    monkeypatch.setattr(U, "_team", lambda: team)
    monkeypatch.setattr(U, "_remote", {})
    monkeypatch.setattr(U, "REMOTE_EVERY", 1000.0)

    def keeps():
        (record,) = team.sent.values()
        record.update(status=U.KEPT, updated_by="priya")

    scene.at[58] = keeps
    out = scene.go("--for", "1m", "--no-cluster-timer")
    assert "was kept by @priya" in out and scene.image == "web:2"


def test_who_keeps_a_teammates_change_hears_where_its_timer_is(scene, monkeypatch):
    team = Team()
    monkeypatch.setattr(U, "_team", lambda: team)
    scene.at[10] = lambda: (_ for _ in ()).throw(SystemExit(9))  # the teammate's terminal goes on without this test
    scene.go("--no-cluster-timer")
    (record,) = team.sent.values()
    U._path(record["id"]).unlink()  # another machine: only the server has it
    record.update(by="priya")
    out = scene.say("keep", record["id"])
    assert "✓ kept" in out and "its timer is in the terminal of @priya, which hears of this within seconds if it is online" in out


def test_the_team_hears_nothing_about_this_machine_and_this_machine_forgets_nothing(scene, monkeypatch):
    team = Team()
    monkeypatch.setattr(U, "_team", lambda: team)
    monkeypatch.setattr(U, "REMOTE_EVERY", 0.0)
    scene.detach()
    (sent,) = team.sent.values()
    assert "terminal" not in sent and sent["cluster_timer"]["armed"]
    assert scene.rec["terminal"] == try_cli._this_terminal() == U.load(sent["id"])["terminal"]


def test_ctrl_c_while_arming_finishes_that_first(scene, monkeypatch):
    import signal

    def interrupt(verb, kind, name):
        if (verb, kind) == ("create", "role"):
            signal.raise_signal(signal.SIGINT)

    scene.world.made.refuse = interrupt
    scene.at[3] = lambda: scene.world.made.rehearse(succeeded=1)
    out = scene.go()
    assert "Ctrl-C again stops" in out and "is armed in the cluster" in out and scene.crons() and scene.rec["status"] == U.ARMED


# ── what the command changed ─────────────────────────────────────────────────

def touched(kind, name, ns=NS, version="networking.k8s.io/v1", changes=True):
    return reach.Touched(version, kind, name, ns, changes, "x")


WEB = touched("Deployment", "web", version="apps/v1")


def test_what_can_not_be_put_back_is_named_beside_what_can(scene, monkeypatch):
    scene.will = reach.Reach(True, [WEB, touched("Ingress", "web")])
    monkeypatch.setattr(reach, "became", lambda *a: ["ingress/web changed"])
    out = scene.go("--for", "1m")
    assert "no undo for ingress/web changed" in out and "not put back: ingress/web changed" in out


def test_a_command_without_any_undo_is_not_run(scene):
    scene.will = reach.Reach(True, [touched("PersistentVolumeClaim", "data", version="v1")])
    out = scene.go(command=("kubectl", "delete", "pvc", "data"))
    assert scene.exit == 2 and "there is no undo for persistentvolumeclaim/data" in out and "Nothing was run" in out and scene.image == "web:1"


def test_a_namespace_is_not_deleted_on_a_timer(scene):
    scene.will = reach.Reach(True, [WEB, touched("Namespace", "shop", "", "v1")])
    out = scene.go(command=("kubectl", "delete", "-f", "all.yaml"))
    assert scene.exit == 2 and "deletes the namespace shop with everything in it" in out and scene.image == "web:1"


def test_it_watches_where_the_command_works(scene):
    scene.mp.setattr(U, "default_namespace", lambda ctx=None: "default")
    scene.will = reach.Reach(True, [WEB])
    out = scene.go("--for", "1m", command=("kubectl", "apply", "-f", "web.yaml"))
    assert scene.rec["namespace"] == "shop" and "works in shop" in out


def test_two_namespaces_at_once_are_not_run(scene):
    scene.will = reach.Reach(True, [WEB, touched("Deployment", "web", "pay", "apps/v1")])
    out = scene.go()
    assert scene.exit == 2 and "pay and shop" in out and "Nothing was run" in out and scene.image == "web:1"


def test_nothing_changed_is_only_said_when_that_is_known(scene, monkeypatch):
    scene.command = lambda s: None
    assert "nothing to undo: the command changed nothing" in scene.go(command=("kubectl", "apply", "-f", "web.yaml"))
    scene.will = reach.Reach()
    out = scene.go(command=("sh", "-c", "kubectl -n prod delete deploy x"))
    assert "changed nothing" not in out and "nothing changed" not in out
    assert "sniffdog sees no change in shop" in out and "it can't see, and there is no undo for that" in out
    monkeypatch.setattr(reach, "survey", lambda *a, seen=[]: {"ingress/web": str(len(seen))} if not seen.append(1) else {})
    assert "ingress/web changed" in scene.go(command=("sh", "-c", "x")) and "nothing changed" not in out


def test_what_somebody_else_changes_in_the_same_moment_is_not_undone(scene):
    """A colleague, or a deployment pipeline, works in the same namespace while the command runs."""
    scene.command = lambda s: (set_image("web:2")(s), set_data(MODE="theirs")(s))
    scene.will = reach.Reach(True, [WEB])
    out = scene.go("--for", "1m")
    assert [c["name"] for c in scene.rec["changes"]] == ["web"] and scene.image == "web:1"
    assert "changed meanwhile by somebody else, and left alone: configmap/cfg" in out
    assert scene.world.server.get("configmaps", "cfg")["data"]["MODE"] == "theirs"
    scene.will = reach.Reach(True, reads=True)  # the command itself only looks
    out = scene.go(command=("kubectl", "get", "deploy"))
    assert "nothing to undo: the command changed nothing" in out and "changed meanwhile by somebody else" in out


def test_with_a_script_that_can_not_be_told_and_that_is_said(scene):
    scene.command = lambda s: (set_image("web:2")(s), set_data(MODE="theirs")(s))
    scene.will = reach.Reach()
    out = scene.go("--for", "1m", command=("./deploy.sh",))
    assert "whatever changed there meanwhile counts as this command's" in out and len(scene.rec["changes"]) == 2


def test_helm_changes_only_what_is_its_releases(scene):
    scene.world.server.edit("deployments", "web", lambda o: o["metadata"]["annotations"].update({"meta.helm.sh/release-name": "web"}))
    scene.command = lambda s: (set_image("web:2")(s), set_data(MODE="theirs")(s))
    scene.will = reach.Reach()
    out = scene.go("--for", "1m", command=("helm", "upgrade", "web", "./chart"))
    assert [c["name"] for c in scene.rec["changes"]] == ["web"] and "somebody else, and left alone: configmap/cfg" in out


def test_nothing_was_run_is_said_when_the_namespace_can_not_be_read(scene, monkeypatch):
    def refused(clients, ns):
        raise kube.ApiError(403, "forbidden", {})

    monkeypatch.setattr(U, "list_deployments", refused)
    out = scene.go()
    assert scene.exit == 1 and "Nothing was run" in out and "in shop" in out and scene.image == "web:1"


def test_what_is_piped_in_is_read_once_and_given_to_the_command(scene, monkeypatch):
    seen = {}

    def foresee(argv, env, clients, ns, stdin, run):
        seen["asked"] = stdin
        return reach.Reach(True, [WEB])

    def run(argv, env=None, input=None):
        seen["ran"] = input
        scene.run(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(reach, "foresee", foresee)
    monkeypatch.setattr(try_cli.subprocess, "run", run)
    scene.say("--for", "1m", "--", "kubectl", "apply", "-f", "-", input="kind: Deployment\n")
    assert seen == {"asked": b"kind: Deployment\n", "ran": b"kind: Deployment\n"}


# ── Helm ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command,keeps,advice", [
    ("helm uninstall web", False, "`helm rollback` can't bring it back: `helm install` makes it a release again"),
    ("helm uninstall web --keep-history", False, "`helm rollback web -n shop` is the complete undo"),
    ("helm install web ./chart", True, "`helm uninstall web -n shop` is the complete undo"),
    ("helm upgrade web ./chart --install", True, "`helm uninstall web -n shop` is the complete undo"),
    ("helm upgrade web ./chart", False, "`helm rollback web -n shop` is the complete undo"),
])
def test_helm_gets_the_advice_that_works(scene, command, keeps, advice):
    release = {"meta.helm.sh/release-name": "web"}
    if keeps:  # it was not there before
        dep = scene.world.server.objects.pop(("deployments", "web"))
        dep["metadata"]["annotations"].update(release)
        dep["metadata"].pop("uid")
        scene.command = lambda s: s.put("deployments", dep)
    else:
        scene.world.server.edit("deployments", "web", lambda o: o["metadata"]["annotations"].update(release))
        scene.command = (lambda s: s.objects.pop(("deployments", "web"))) if "uninstall" in command else both
    out = scene.go("--for", "1m", command=command.split())
    assert advice in out


# ── the button in Slack says the same ────────────────────────────────────────

def in_slack(scene, action="try_keep"):
    from sniffdog import slack

    scene.mp.setattr(slack, "allowed", lambda *a: True)
    try:
        return slack.act(action, scene.rec["id"], "U1", "rev")
    except slack.NotDone as no:  # what did not happen is said to whoever pressed, and the message keeps its buttons
        return str(no)


def test_kept_in_slack_means_gone_too(scene):
    scene.detach()
    said = in_slack(scene)
    assert "kept by <@U1>" in said and "gone from the cluster" in said and scene.crons() == [] and scene.rec["status"] == U.KEPT


def test_a_timer_that_can_not_be_removed_is_not_kept_in_slack_either(scene):
    scene.detach()
    scene.refuse("delete", "patch")
    said = in_slack(scene)
    assert "could not be kept" in said and "still armed in the cluster" in said and "kubectl -n shop delete cronjob" in said
    assert scene.rec["status"] == U.ARMED
    scene.refuse("delete")
    said = in_slack(scene)
    assert "white_check_mark" not in said and "switched off" in said and scene.rec["status"] == U.ARMED


def test_too_late_in_slack(scene):
    scene.detach()
    scene.now = scene.rec["deadline"] + 20
    scene.fires()
    assert "too late" in in_slack(scene) and scene.rec["status"] == U.EXPIRED


def test_a_change_that_went_back_in_part_is_told_part_by_part(scene):
    """Somebody else (an autoscaler) moved the number of pods: that stays, and the pods went back."""
    from .test_try_timer import scale

    scene.command = both
    scene.detach()
    scale(9)(scene.world.server)
    scene.now = scene.rec["deadline"] + 100
    scene.fires()
    out = scene.say()
    assert "deployment/web (replicas) was edited after your command, so that was left as it is, and the rest went back" in out
    assert scene.image == "web:1" and scene.world.server.get("deployments", "web")["spec"]["replicas"] == 9


# ── and our own tests, which change things at the same time ──────────────────

def copy_of_a_test(name):
    """A Deployment as a test makes it beside the live one: with its pods' labels, for its share of the traffic."""
    plural, obj = copy.deepcopy(DEP)
    obj["metadata"] = {"name": name, "namespace": NS, "uid": f"uid-{name}", "labels": {
        "app": "web", "sniffdog.io/arm": "treatment", "app.kubernetes.io/managed-by": "sniffdog"}}
    return plural, obj


def test_the_copies_of_a_test_are_nobodys_change(monkeypatch, tmp_path):
    """One ends and another one starts while a script runs. An undo that made the first one again would put a pod of a finished test
    into the live traffic, and one that deletes the second would end a test."""
    s = Scene(monkeypatch, tmp_path, DEP, CM, SVC, copy_of_a_test("web-sdtabc123"))
    s.will = reach.Reach()  # a script: nobody can say beforehand what it touches

    def meanwhile(server):
        set_image("web:2")(server)
        del server.objects[next(k for k in server.objects if "web-sdtabc123" in str(k))]
        server.put(*copy_of_a_test("web-sdtdef456"))

    s.command = meanwhile
    s.at[2] = lambda: s.world.made.rehearse(succeeded=1)
    out = s.go("--detach", "--for", "10m", command=("make", "deploy"))
    assert [f"{c['resource']}/{c['name']}" for c in s.rec["changes"]] == ["deployment/web"] and "sdt" not in out
    s.say("undo", s.rec["id"])
    assert s.image == "web:1" and {k for k in map(str, s.world.server.objects) if "sdt" in k} == {
        k for k in map(str, s.world.server.objects) if "web-sdtdef456" in k}


IN_A_TEST = "fc_1: Sniffdog tests a change on 1 of its 3 pods, until {} UTC at the latest"


def under_test(scene, until):
    said = IN_A_TEST.format(time.strftime("%Y-%m-%d %H:%M", time.gmtime(scene.now + until)))
    scene.world.server.edit("deployments", "web", lambda o: o["metadata"].setdefault("annotations", {}).update({MARK: said}))


def test_a_workload_that_is_being_tested_right_now_is_left_alone(scene):
    """How it is now has a change in it that nobody has proven, and an undo would ship that to all of its pods."""
    under_test(scene, 1200)
    out = scene.go()
    assert scene.exit == 1 and scene.image == "web:1" and not U.all_records(5) and not scene.crons()
    assert f"{NS}/web is being tested right now (fc_1: Sniffdog tests a change on 1 of its 3 pods" in out and "Nothing was run" in out
    scene.will = reach.Reach()
    out = scene.go(command=("make", "deploy"))
    assert scene.exit == 1 and scene.image == "web:1" and "the command can't say beforehand what it touches, and" in out


def test_a_test_on_another_workload_and_one_that_is_long_over_are_in_nobodys_way(scene):
    under_test(scene, 1200)
    scene.will, scene.command = reach.Reach(known=True, objects=[touched("ConfigMap", "cfg", version="v1")]), set_data(a="2")
    scene.detach()
    scene.say("undo", scene.rec["id"])
    under_test(scene, -3600)
    scene.will, scene.command = None, set_image("web:2")
    scene.now += 5
    scene.at[scene.now - scene.started + 2] = lambda: scene.world.made.rehearse(succeeded=1)
    scene.go("--detach", "--for", "10m")
    assert scene.exit == 0 and scene.image == "web:2"


def test_names_in_a_teammates_record_are_not_enough_to_switch_a_job_off(scene):
    """An account that may not list reads the timer's jobs by the names in the record, and a teammate can have written those."""
    scene.detach()
    theirs, made = "nightly-backup", scene.world.made
    made.store[("cron_job", theirs)] = {"metadata": {"name": theirs, "labels": {"app": "backup"}}, "spec": {"schedule": "0 2 * * *"}}
    made.refuse = lambda verb, kind, name: (403, "you may not list") if (verb, kind) == ("list", "cron_job") else None
    ours = scene.crons()
    assert set(U.live_crons(scene.world.clients, NS, scene.rec["id"], [*ours, theirs])) == set(ours) - {theirs} != set()
    U.stop_timer(scene.world.clients, NS, scene.rec["id"], [*ours, theirs])
    assert not made.store[("cron_job", theirs)]["spec"].get("suspend")


def test_a_change_made_here_is_put_back_from_what_this_machine_wrote_down(scene, monkeypatch):
    """Whatever a server answers: what an undo writes into the cluster is not its to say. Who kept the change is."""
    scene.detach()
    mine = scene.rec
    theirs = copy.deepcopy(mine) | {"deadline": mine["deadline"] + 300, "command": "something else", "updated_by": "bob"}
    theirs["changes"][0]["before"]["object"]["spec"]["replicas"] = 99
    got = U._newer(mine, theirs)
    assert got["changes"] == mine["changes"] and got["command"] == mine["command"] and got["deadline"] == theirs["deadline"]
    sealed = copy.deepcopy(mine)
    sealed["changes"][0]["before"] = {"sealed": "sdenc1:xyz"}  # a teammate's change, of which this machine only has a locked copy
    assert U._newer(sealed, theirs)["changes"] == theirs["changes"]


def test_a_time_is_said_as_the_clock_here_shows_it_and_as_the_cluster_has_it(monkeypatch):
    from sniffdog import try_cli

    at = 1_790_000_000.0  # 14:13 UTC
    monkeypatch.setattr(try_cli.time, "localtime", lambda ts: time.gmtime(ts + 5.5 * 3600))
    assert try_cli._utc(at) == "19:43 (14:13 UTC)"
    monkeypatch.setattr(try_cli.time, "localtime", time.gmtime)
    assert try_cli._utc(at) == "14:13 UTC"
