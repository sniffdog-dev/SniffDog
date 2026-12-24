"""How an undo timer in the cluster ends: nothing of it is left behind, nothing is deleted under an undo that is running, and it only
counts as gone once somebody has looked."""

import copy

import pytest

from backend.harness import kube
from backend.harness import undo as U

from .test_try_timer import CM, DEP, NS, World, both, configmap, essence, set_data, set_image

ID = "ch_abcd12"
WHEN = 2_000_000_000.0


@pytest.fixture(params=["Secret", "ConfigMap"])
def world(monkeypatch, request):
    """``request.param``: what holds the copy, by whether this account may make Secrets."""
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group="", namespace="": resource != "secrets" or request.param == "Secret")
    w = World(monkeypatch, DEP, CM)
    w.changes = w.run(both)
    armed, why, w.names = w.arm(w.changes)
    assert armed, why
    return w


def kinds_left(w):
    return sorted({k for k, _ in w.made.store if k not in ("pod", "event")})


# ── everything belongs to it ─────────────────────────────────────────────────

def test_after_the_undo_nothing_of_it_is_left(world):
    assert len(world.made.names("cron_job")) == 2  # the pods and their number go back each for itself
    assert world.fire() == [] and kinds_left(world) == []


def test_as_long_as_one_part_is_not_done_its_account_stays(world):
    first, second = world.made.names("cron_job")
    assert world.fire_one(first) == ""
    assert world.made.names("cron_job") == [second] and {"role", "service_account"} < set(kinds_left(world))
    assert world.fire_one(second) == "" and kinds_left(world) == []


def test_when_its_keeper_ends_everything_ends(world):
    """Nobody ever comes back, and the undo held back: the cluster clears it away."""
    set_image("theirs:1")(world.server)
    assert world.fire()
    (keeper,) = [n for n in world.made.names("job") if n.endswith("-keeper")]
    spec = world.made.store[("job", keeper)]["spec"]
    assert spec["parallelism"] == 0 and spec["ttlSecondsAfterFinished"] == 0 and spec["activeDeadlineSeconds"] > U.CATCH_UP
    del world.made.store[("job", keeper)]
    world.made.collect()
    assert kinds_left(world) == []


@pytest.mark.parametrize("last", range(0, 9))
def test_a_terminal_that_dies_while_arming_leaves_only_what_the_cluster_clears_away(monkeypatch, last):
    w = World(monkeypatch, DEP)
    changes = w.run(both)
    count = iter(range(99))

    class Killed(BaseException):
        pass

    def die(verb, kind, name):
        if verb == "create" and next(count) == last or verb == "delete":
            raise Killed  # no goodbye: what was made stays

    w.made.refuse = die
    try:
        w.arm(changes)
        assert last > 7
    except Killed:
        pass
    w.made.refuse = lambda *a: None
    if left := w.made.names("job"):
        keeper = next(n for n in left if n.endswith("-keeper"))
        assert all(k == ("job", keeper) or o["metadata"].get("ownerReferences") for k, o in w.made.store.items())
        del w.made.store[("job", keeper)]
        w.made.collect()
    assert kinds_left(w) == []


def test_ctrl_c_while_arming_takes_away_what_was_made(monkeypatch):
    w = World(monkeypatch, DEP)
    changes = w.run(both)

    def stop(verb, kind, name):
        if (verb, kind) == ("create", "config_map"):
            raise KeyboardInterrupt

    w.made.refuse = stop
    with pytest.raises(KeyboardInterrupt):
        w.arm(changes)
    assert kinds_left(w) == []


@pytest.mark.parametrize("kind", ["service_account", "role", "role_binding", "config_map", "cron_job", "job"])
def test_a_refusal_half_way_leaves_nothing_and_says_what_the_cluster_said(monkeypatch, kind):
    w = World(monkeypatch, DEP)
    changes = w.run(both)
    said = f'{kind}s is forbidden: User "dev" cannot create resource "{kind}s" in API group "" in the namespace "shop"'
    w.made.refuse = lambda v, k, n: (403, said) if (v, k) == ("create", kind) else None
    armed, why, _ = w.arm(changes)
    assert not armed and "did not let the timer in" in why and "cannot create resource" in why and kinds_left(w) == []


def test_a_namespace_that_is_being_deleted_is_named(monkeypatch):
    w = World(monkeypatch, DEP)
    changes = w.run(both)
    w.made.refuse = lambda v, k, n: (403, 'jobs.batch "x" is forbidden: unable to create new content in namespace shop because it is '
                                          'being terminated') if v == "create" else None
    assert w.arm(changes)[:2] == (False, "shop is being deleted")


def loses_the_answer(w, kind, then=lambda: None):
    """The cluster makes it, and the connection breaks before that is heard of."""
    make = w.made._create

    def create(k, name, body, *rest):
        out = make(k, name, body, *rest)
        if k == kind:
            then()
            raise ConnectionError("connection reset by peer")
        return out

    w.made._create = create


def test_what_was_made_and_never_heard_of_is_taken_away_too(monkeypatch):
    w = World(monkeypatch, DEP)
    changes = w.run(set_image("web:2"))
    loses_the_answer(w, "cron_job")
    armed, why, left = w.arm(changes)
    assert not armed and "connection reset" in why and left == [] and kinds_left(w) == []


def test_what_can_not_be_taken_away_is_named_even_if_nobody_heard_that_it_was_made(monkeypatch):
    w = World(monkeypatch, DEP)
    changes = w.run(set_image("web:2"))

    def cut():
        w.made.refuse = lambda v, k, n: (_ for _ in ()).throw(ConnectionError("no route to host"))

    loses_the_answer(w, "cron_job", cut)
    armed, why, left = w.arm(changes)
    assert not armed and left == ["CronJob/sniffdog-undo-abcd12-0"] and w.made.names("cron_job")


# ── ending it ────────────────────────────────────────────────────────────────

def test_it_is_gone_only_when_somebody_has_looked(world):
    assert U.stop_timer(world.clients, NS, ID) == U.Stopped()
    assert kinds_left(world) == []


def test_who_may_not_delete_hears_so_and_it_is_switched_off(world):
    world.made.refuse = lambda v, k, n: (403, f'cronjobs.batch "{n}" is forbidden: User "eve" cannot delete resource "cronjobs" in API '
                                              'group "batch" in the namespace "shop"') if v == "delete" else None
    stopped = U.stop_timer(world.clients, NS, ID)
    assert stopped.gone and stopped.left == sorted(world.made.names("cron_job")) and "cannot delete resource" in stopped.why
    assert all(world.made.store[("cron_job", n)]["spec"]["suspend"] for n in stopped.left)


def test_who_may_neither_delete_nor_switch_off_hears_that_it_is_still_armed(world):
    world.made.refuse = lambda v, k, n: (403, "no") if v in ("delete", "patch") else None
    stopped = U.stop_timer(world.clients, NS, ID)
    assert not stopped.gone and len(stopped.left) == 2 and stopped.why


def test_a_connection_that_breaks_is_not_an_ended_timer(world):
    def cut(v, k, n):
        raise ConnectionError("reset by peer")

    world.made.refuse = cut
    stopped = U.stop_timer(world.clients, NS, ID, ["a-0"])
    assert not stopped.gone and stopped.left == ["a-0"] and "reset by peer" in stopped.why


def test_an_account_that_may_read_them_by_name_only_can_end_it(world):
    names = world.made.names("cron_job")
    world.made.refuse = lambda v, k, n: (403, "no list") if (v, k) == ("list", "cron_job") else None
    assert U.stop_timer(world.clients, NS, ID, names).gone and not world.made.names("cron_job")


def test_an_undo_that_is_running_is_not_cut_off(world):
    first, second = world.made.names("cron_job")
    world.made.start(first)
    stopped = U.stop_timer(world.clients, NS, ID)
    assert not stopped.gone and stopped.begun == "running"
    assert {first, second} == set(world.made.names("cron_job"))
    assert world.fire_one(first) == ""  # it gets through, and what is left can be ended
    assert U.stop_timer(world.clients, NS, ID).gone and kinds_left(world) == []


def test_an_undo_that_starts_while_it_is_being_ended_is_noticed(world):
    first = world.made.names("cron_job")[0]

    def starts(v, k, n):
        if (v, k, n) == ("delete", "cron_job", first) and ("job", f"{first}-1") not in world.made.store:
            world.made.start(first, late=True)
            world.made.store[("job", f"{first}-1")]["metadata"].pop("ownerReferences")  # its owner is not known to be gone yet

    world.made.refuse = starts
    assert U.stop_timer(world.clients, NS, ID).begun == "running"


# ── moving it ────────────────────────────────────────────────────────────────

def schedules(w):
    return {n: w.made.store[("cron_job", n)]["spec"]["schedule"] for n in w.made.names("cron_job")}


def test_its_time_moves_and_its_keeper_outlasts_it(world):
    names = world.made.names("cron_job")
    (keeper,) = [n for n in world.made.names("job") if n.endswith("-keeper")]
    world.made.store[("job", keeper)]["spec"]["activeDeadlineSeconds"] = 60
    assert U.move_timer(world.clients, NS, ID, names, WHEN, WHEN + 300) == ""
    assert set(schedules(world).values()) == {U.cron_minute_after(WHEN + 300)}
    born = U._ts("2026-12-24T10:00:00Z")
    assert world.made.store[("job", keeper)]["spec"]["activeDeadlineSeconds"] == WHEN + 300 + U.CLEARED_AFTER - born


def test_a_time_that_can_be_moved_only_in_part_stays_the_old_one(world):
    names, was = world.made.names("cron_job"), schedules(world)
    world.made.refuse = lambda v, k, n: (403, "cannot patch") if (v, n) == ("patch", names[1]) else None
    assert "cannot patch" in U.move_timer(world.clients, NS, ID, names, WHEN, WHEN + 300)
    assert schedules(world) == was


def test_a_running_undo_is_not_given_more_time(world):
    names = world.made.names("cron_job")
    world.made.start(names[0])
    assert "begun" in U.move_timer(world.clients, NS, ID, names, WHEN, WHEN + 300)


# ── does it work here? ───────────────────────────────────────────────────────

def look(w, waited=10.0):
    return U.rehearsal(w.clients, NS, ID, waited)


def test_the_rehearsal_runs_the_very_steps_of_the_undo_and_changes_nothing(world):
    (check,) = [o for (k, n), o in world.made.store.items() if n.endswith("-check")]
    pod = check["spec"]["template"]["spec"]
    real = [s["args"] for n in world.made.names("cron_job")
            for s in world.made.store[("cron_job", n)]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["initContainers"]]
    ran = [c["args"] for c in [*pod["initContainers"], *pod["containers"]]]
    assert [a[:-1] for a in ran[:-1]] == real and all("--dry-run=server" in a for a in ran)
    cron = world.made.store[("cron_job", world.made.names("cron_job")[0])]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert {k: v for k, v in pod.items() if "ontainers" not in k} == {k: v for k, v in cron.items() if "ontainers" not in k}


def test_until_it_has_run_it_is_not_known(world):
    assert look(world) == (U.CHECKING, "")
    world.made.rehearse(succeeded=1)
    assert look(world) == (U.PROVEN, "")


def waiting(reason, message=""):
    return {"waiting": {"reason": reason, "message": message}}


def ended(message, code=1):
    return {"terminated": {"exitCode": code, "message": message}}


@pytest.mark.parametrize("state,over,waited,says", [
    (waiting("ImagePullBackOff"), False, 60, "can't be pulled there (ImagePullBackOff); SNIFFDOG_KUBECTL_IMAGE names another one"),
    (waiting("ErrImagePull"), False, 60, "registry.k8s.io/kubectl:v1.30.0"),
    (waiting("CreateContainerConfigError", 'configmap "x" not found'), False, 5, 'configmap "x" not found'),
    (ended("exec /bin/kubectl: exec format error", 255), True, 60, "exec format error"),
    (ended("Unable to connect to the server: dial tcp 10.96.0.1:443: i/o timeout"), True, 90, "i/o timeout"),
    (ended('Error from server (Forbidden): deployments.apps "web" is forbidden'), True, 90, "Forbidden"),
])
def test_why_it_can_not_run_there(world, state, over, waited, says):
    world.made.rehearse(state=state, failed=over)
    verdict, why = look(world, waited)
    assert verdict == U.UNPROVEN and says in why, why


@pytest.mark.parametrize("state,waited", [(waiting("ErrImagePull"), 5), (waiting("PodInitializing"), 100), (ended("dial tcp: refused"), 20)])
def test_a_first_failure_is_not_the_answer_yet(world, state, waited):
    world.made.rehearse(state=state)
    assert look(world, waited) == (U.CHECKING, "")


@pytest.mark.parametrize("said", [
    'Error from server (Invalid): testing path "/spec/template" value failed', "the object has been modified; please apply your changes"])
def test_somebody_who_edits_meanwhile_does_not_make_it_unproven(world, said):
    """It ran and reached the cluster; that it would hold back now is for the undo itself."""
    world.made.rehearse(state=ended(said))
    assert look(world) == (U.PROVEN, "")


def test_a_write_that_is_refused_without_a_reason_is_no_answer_by_itself(world):
    """What kubectl says when a test in a JSON patch fails, on v1.31 as on v1.38."""
    world.made.rehearse(state=ended("The request is invalid: the server rejected our request due to an error in our request"))
    assert look(world)[0] == U.TURNED_DOWN


def test_a_pod_that_is_not_let_in_is_named(world):
    (check,) = [n for n in world.made.names("job") if n.endswith("-check")]
    world.made.store[("event", "e")] = {"metadata": {"name": "e", "uid": "e"}, "reason": "FailedCreate", "message": (
        f'Error creating: pods "{check}-x" is forbidden: failed quota: compute: must specify limits.cpu for: disarm')}
    assert look(world) == (U.UNPROVEN, "its pod is not let in: failed quota: compute: must specify limits.cpu for: disarm")


# ── what its pods are like ───────────────────────────────────────────────────

def pods(w):
    for (kind, name), o in w.made.store.items():
        if kind == "cron_job":
            yield o["spec"]["jobTemplate"]["spec"]["template"]
        elif kind == "job" and not name.endswith("-keeper"):
            yield o["spec"]["template"]


def test_they_pass_the_strictest_security_level_and_a_quota_with_limits(world):
    for pod in pods(world):
        for c in [*pod["spec"]["initContainers"], *pod["spec"]["containers"]]:
            sec = c["securityContext"]
            assert sec["seccompProfile"] == {"type": "RuntimeDefault"} and sec["runAsNonRoot"] and not sec["allowPrivilegeEscalation"]
            assert sec["capabilities"] == {"drop": ["ALL"]}
            assert set(c["resources"]["limits"]) == set(c["resources"]["requests"]) == {"cpu", "memory"}


def test_they_stay_out_of_a_service_mesh(world):
    for pod in pods(world):
        assert pod["metadata"]["labels"]["sidecar.istio.io/inject"] == "false"
        assert pod["metadata"]["annotations"]["linkerd.io/inject"] == "disabled"


def workload(image="registry.acme.dev/pay:1", secrets=("acme",), tolerations=()):
    return {"spec": {"containers": [{"name": "a", "image": image}], "imagePullSecrets": [{"name": s} for s in secrets],
                     "tolerations": [dict(t) for t in tolerations]}}


def test_an_image_from_a_registry_of_ones_own_brings_that_registrys_secret(world):
    other = workload("docker.io/library/nginx", ("hub",))
    place = U.where_it_runs(world.clients, NS, "registry.acme.dev/tools/kubectl:1.33", [workload(), other])
    assert place["imagePullSecrets"] == [{"name": "acme"}]
    assert "imagePullSecrets" not in U.where_it_runs(world.clients, NS, "registry.k8s.io/kubectl:v1.33.0", [workload(), other])
    unknown = U.where_it_runs(world.clients, NS, "mirror.acme.dev/kubectl:1.33", [workload(), other])
    assert unknown["imagePullSecrets"] == [{"name": "acme"}, {"name": "hub"}]  # one of them may be the one


def test_they_go_where_the_workloads_of_the_namespace_go(world):
    taint = {"key": "team", "operator": "Equal", "value": "pay", "effect": "NoSchedule"}
    place = U.where_it_runs(world.clients, NS, "registry.k8s.io/kubectl:v1.33.0", [workload(tolerations=[taint]), workload(tolerations=[taint])])
    assert place == {"tolerations": [taint]}


def test_their_sizes_fit_the_namespaces_limits(world):
    world.server.objects[("limitranges", "l")] = {"metadata": {"name": "l"}, "spec": {"limits": [
        {"type": "Container", "min": {"cpu": "50m", "memory": "64Mi"}, "max": {"cpu": "200m", "memory": "1Gi"},
         "maxLimitRequestRatio": {"cpu": "1"}}]}}
    sizes = U.where_it_runs(world.clients, NS, "registry.k8s.io/kubectl:v1.33.0", [])["resources"]
    assert sizes == {"requests": {"cpu": "200m", "memory": "64Mi"}, "limits": {"cpu": "200m", "memory": "128Mi"}}


# ── what it holds ────────────────────────────────────────────────────────────

def test_the_copy_in_the_cluster_holds_only_what_the_command_changed(monkeypatch):
    w = World(monkeypatch, ("configmaps", configmap({"MODE": "a", "DB_URL": "postgres://u:hunter2@db"})))
    start = essence(w.server)
    armed, why, _ = w.arm(w.run(set_data(MODE="b", NEW="1")))
    assert armed, why
    assert "hunter2" not in str(w.made.store)
    assert w.fire() == [] and essence(w.server) == start


def test_two_changes_on_one_object_each_go_back_to_what_they_found(monkeypatch):
    """The older one's time comes first: it must not throw the newer one away, and once that is undone it can go back."""
    w = World(monkeypatch, DEP)
    first = w.run(set_image("web:2"))
    assert w.arm(first)[0]
    older = w.made.names("cron_job")
    second = w.run(set_image("web:3"))
    assert U.arm_cluster_timer(w.clients, "ch_zzzz99", NS, second, WHEN, "kubectl ...")[0]
    newer = [n for n in w.made.names("cron_job") if n not in older]
    now = copy.deepcopy(essence(w.server))
    assert "test failed" in w.fire_one(older[0]) and essence(w.server) == now
    assert w.fire_one(newer[0]) == ""
    assert w.server.get("deployments", "web")["spec"]["template"]["spec"]["containers"][0]["image"] == "web:2"
    assert U.undo_change(w.clients, NS, first[0])[0]
    assert w.server.get("deployments", "web")["spec"]["template"]["spec"]["containers"][0]["image"] == "web:1"


@pytest.mark.parametrize("command", [both, set_image("web:2")], ids=["pods and their number", "pods"])
@pytest.mark.parametrize("steps", [0, 1])
def test_a_pod_that_is_lost_half_way_is_tried_again_and_gets_through(monkeypatch, command, steps):
    w = World(monkeypatch, DEP)
    start = essence(w.server)
    changes = w.run(command)
    assert w.arm(changes)[0]
    for name in w.made.names("cron_job"):
        w.fire_one(name, steps)
        why = w.fire_one(name)
        assert not why or steps  # what was written already is not written again: it holds back, and everything is as it was
    assert essence(w.server) == start
    assert all(U.is_reverted(w.server.get("deployments", "web"), c) for c in changes)


def test_a_pod_templates_values_are_in_a_secret_and_nowhere_else(monkeypatch):
    monkeypatch.setattr(kube, "can_i", lambda *a: True)
    w = World(monkeypatch, DEP)
    env = lambda v: lambda s: s.edit("deployments", "web", lambda o: o["spec"]["template"]["spec"]["containers"][0].update(  # noqa: E731
        env=[{"name": "PIN", "value": v}]))
    env("hunter1")(w.server)
    start = essence(w.server)
    assert w.arm(w.run(env("hunter2")))[0]
    holds = {k for (k, _), o in w.made.store.items() if "hunter" in str(o)}
    assert holds == {"secret"} and not w.made.names("config_map")
    assert w.fire() == [] and essence(w.server) == start and kinds_left(w) == []


def test_a_cluster_that_lets_nobody_make_secrets_by_hand_gets_a_configmap(monkeypatch):
    monkeypatch.setattr(kube, "can_i", lambda *a: True)
    w = World(monkeypatch, DEP)
    changes = w.run(both)
    w.made.refuse = lambda v, k, n: (403, "admission webhook \"policy\" denied the request: secrets come from the vault") if (
        v, k) == ("create", "secret") else None
    assert w.arm(changes)[0] and w.made.names("config_map") and not w.made.names("secret")
    assert w.fire() == [] and kinds_left(w) == []


def test_secrets_are_never_read_or_listed(monkeypatch):
    monkeypatch.setattr(kube, "can_i", lambda *a: True)
    w = World(monkeypatch, DEP)
    assert w.arm(w.run(both))[0]
    U.stop_timer(w.clients, NS, ID)
    assert {v for v, k, _ in w.made.asked if k == "secret"} == {"create", "delete"} or {v for v, k, _ in w.made.asked if k == "secret"} == {"create"}


# ── asked beforehand ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("status,said,why", [
    (403, 'pods "sniffdog-undo-x" is forbidden: violates PodSecurity "restricted:latest": seccompProfile',
     "the namespace would not let the undo's pod in: violates PodSecurity \"restricted:latest\": seccompProfile"),
    (403, 'pods "sniffdog-undo-x" is forbidden: exceeded quota: q, requested: pods=1, used: pods=0, limited: pods=0',
     "the namespace would not let the undo's pod in: exceeded quota: q, requested: pods=1, used: pods=0, limited: pods=0"),
    (422, "pods \"x\" is invalid: ValidatingAdmissionPolicy 'team' with binding 'team' denied request: every pod names its team",
     "the namespace would not let the undo's pod in: every pod names its team (policy team)"),
    (403, 'pods "x" is forbidden: unable to create new content in namespace shop because it is being terminated', "shop is being deleted"),
    (403, 'pods is forbidden: User "dev" cannot create resource "pods" in API group "" in the namespace "shop"', ""),  # it can't ask
    (400, 'admission webhook "x" does not support dry run', ""), (500, 'failed calling webhook "x"', ""), (201, "", "")])
def test_the_namespace_is_asked_with_the_undos_own_pod(monkeypatch, status, said, why):
    import json

    seen = {}

    def request(api, method, path, params=None, body=None, **kw):
        seen.update(method=method, path=path, params=params, body=body)
        return status, json.dumps({"kind": "Status", "message": said}).encode()

    monkeypatch.setattr(kube, "request", request)
    clients = U.Clients(apps=None, core=None, api=object())
    assert U.not_let_in(clients, NS, "registry.k8s.io/kubectl:v1.33.0", {"imagePullSecrets": [{"name": "acme"}]}) == why
    assert seen["path"].endswith("/namespaces/shop/pods") and seen["params"] == [("dryRun", "All")]
    spec = seen["body"]["spec"]
    assert spec["imagePullSecrets"] == [{"name": "acme"}] and spec["containers"][0]["securityContext"]["seccompProfile"]


def test_a_cluster_with_another_clock_is_noticed(monkeypatch):
    clients = U.Clients(apps=None, core=None, api=object())
    monkeypatch.setattr(U.time, "time", lambda: 1000.0)
    for there, ahead in ((1000.4, 0.0), (1300.0, 300.0), (400.0, -600.0), (None, 0.0)):
        monkeypatch.setattr(kube, "server_time", lambda api, timeout=None, t=there: t)
        assert U.clock_ahead(clients) == ahead


def test_a_trial_run_is_no_incident_and_an_undo_that_fails_is_one(world):
    from backend.harness.workload import is_copy

    for (kind, name), o in world.made.store.items():
        if kind == "job":
            assert is_copy(o) and is_copy({"involvedObject": {"name": f"{name}-x7k2p"}}), name
    (first, *_) = world.made.names("cron_job")
    world.made.start(first)
    assert not is_copy(world.made.store[("job", f"{first}-1")]) and not is_copy({"involvedObject": {"name": f"{first}-29384756-x7k2p"}})
