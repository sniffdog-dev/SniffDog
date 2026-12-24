"""What `sniffdog try` counts as a change, and that each part of it goes back for itself: labels, notes and settings as well as
the pods, in one write that is made whole or not at all."""

import json

import pytest

from backend.harness import undo as U

from .test_try_timer import CM, DEP, NS, SVC, World, _kept, _without_server_ids, both, deployment, essence, note, scale, set_image

APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def on_deployment(change):
    return lambda s: s.edit("deployments", "web", change)


def label(value):
    return on_deployment(lambda o: o["metadata"].setdefault("labels", {}).update(tier=value))


def recreate(o):
    o["spec"]["strategy"] = {"type": "Recreate"}


def applied(s):
    """What `kubectl apply -f` of a new manifest does: pods, a label, a setting and kubectl's own note."""
    set_image("web:2")(s)
    label("gold")(s)
    on_deployment(recreate)(s)
    on_deployment(lambda o: o["metadata"].setdefault("annotations", {}).update({APPLIED: '{"image":"web:2"}'}))(s)


HANDMADE = {"apiVersion": "apps/v1", **deployment()}
HANDMADE["metadata"].update(labels={"app": "web"}, annotations={APPLIED: '{"image":"web:1"}', "team": "pay"})
OTHERS = {
    "a label": ([DEP], label("gold"), "label tier added"),
    "a note": ([DEP], note("deployments", "web"), "annotation owner added"),
    "a setting": ([DEP], on_deployment(recreate), "strategy"),
    "a pause": ([DEP], on_deployment(lambda o: o["spec"].update(paused=True)), "paused"),
    "a label taken off": ([("deployments", HANDMADE)], on_deployment(lambda o: o["metadata"].pop("labels")), "label app removed"),
    "a whole apply": ([("deployments", HANDMADE)], applied, "image web:1 → web:2"),
    "a note on a service": ([SVC], note("services", "web"), "annotation owner added"),
    "a note on a configmap": ([CM], note("configmaps", "cfg"), "annotation owner added"),
}


@pytest.mark.parametrize("case", list(OTHERS))
def test_it_is_a_change_and_goes_back_from_the_terminal(monkeypatch, case):
    objects, command, words = OTHERS[case]
    world = World(monkeypatch, *objects)
    start = essence(world.server)
    (change,) = world.run(command)
    assert words in "; ".join(change.words)
    (change,) = _kept([change])
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok, said
    assert tidy(essence(world.server)) == tidy(start)
    assert U.undo_change(world.clients, NS, change) == (True, U.undo_change(world.clients, NS, change)[1])  # twice is once


@pytest.mark.parametrize("case", list(OTHERS))
def test_it_goes_back_from_the_cluster(monkeypatch, case):
    objects, command, _ = OTHERS[case]
    world = World(monkeypatch, *objects)
    start = essence(world.server)
    armed, why, _ = world.arm(world.run(command))
    assert armed, why
    assert world.fire() == []
    assert tidy(essence(world.server)) == tidy(start)


def tidy(state):
    """An empty map is as good as none."""
    out = _without_server_ids(state)
    for o in out.values():
        for part in ("labels", "annotations"):
            if not o["metadata"].get(part):
                o["metadata"].pop(part, None)
    return out


def test_kubectls_own_note_alone_is_no_change(monkeypatch):
    world = World(monkeypatch, DEP, CM)
    assert world.run(lambda s: (on_deployment(lambda o: o["metadata"].setdefault("annotations", {}).update({APPLIED: "{}"}))(s),
                                s.edit("configmaps", "cfg", lambda o: o["metadata"].setdefault("annotations", {}).update({APPLIED: "{}"})))) == []


@pytest.mark.parametrize("how", ["terminal", "cluster"])
def test_what_somebody_else_changed_meanwhile_stays_and_the_rest_goes_back(monkeypatch, how):
    world = World(monkeypatch, ("deployments", HANDMADE))
    changes = world.run(applied)
    if how == "cluster":
        assert world.arm(changes)[0]
    note("deployments", "web")(world.server)  # another note, by somebody else
    on_deployment(lambda o: o["metadata"]["labels"].update(cost="7"))(world.server)
    if how == "cluster":
        assert world.fire() == []
    else:
        assert U.undo_change(world.clients, NS, _kept(changes)[0])[0]
    now = world.server.get("deployments", "web")
    assert now["spec"]["template"]["spec"]["containers"][0]["image"] == "web:1" and "strategy" not in now["spec"]
    assert now["metadata"]["labels"] == {"app": "web", "cost": "7"}
    assert now["metadata"]["annotations"]["owner"] == "them" and now["metadata"]["annotations"][APPLIED] == '{"image":"web:1"}'


def test_replicas_that_somebody_moved_do_not_keep_the_pods_from_going_back(monkeypatch):
    world = World(monkeypatch, DEP)
    assert world.arm(world.run(both))[0]
    scale(9)(world.server)
    assert len(world.fire()) == 1  # the job for the replicas held back, the one for the pods did not
    now = world.server.get("deployments", "web")
    assert now["spec"]["replicas"] == 9 and now["spec"]["template"]["spec"]["containers"][0]["image"] == "web:1"


def test_a_deleted_deployment_comes_back_from_the_cluster_too(monkeypatch):
    world = World(monkeypatch, ("deployments", HANDMADE))
    start = essence(world.server)
    changes = world.run(lambda s: s.objects.pop(("deployments", "web")))
    armed, why, _ = world.arm(changes)
    assert armed, why
    assert world.fire() == [] and tidy(essence(world.server)) == tidy(start)


def test_a_deployment_replaced_by_force_goes_back(monkeypatch):
    """`kubectl replace --force` deletes it and makes it again: what has the name now is what the command left."""
    world = World(monkeypatch, DEP)
    start = essence(world.server)

    def force(s):
        s.objects.pop(("deployments", "web"))
        s.put("deployments", deployment("web:3", replicas=4))

    (change,) = _kept(world.run(force))
    assert change.after_uid == world.server.get("deployments", "web")["metadata"]["uid"]
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok, said
    assert tidy(essence(world.server)) == tidy(start)


def test_a_record_from_the_released_version_can_still_be_undone(monkeypatch):
    world = World(monkeypatch, DEP)
    (change,) = world.run(both)
    old = json.loads(json.dumps(change.to_dict()))
    for new in ("after_parts",):
        old.pop(new)
    old["before"].pop("object")
    ok, said = U.undo_change(world.clients, NS, U.Change.from_dict(old))
    now = world.server.get("deployments", "web")
    assert ok and now["spec"]["replicas"] == 1 and now["spec"]["template"]["spec"]["containers"][0]["image"] == "web:1", said


def test_a_field_this_program_does_not_know_survives_an_undo(monkeypatch):
    """A newer cluster has fields the client library drops when it reads an object into its own models."""
    dep = deployment()
    dep["spec"]["brandNew"] = {"field": 1}
    world = World(monkeypatch, ("deployments", dep))
    (change,) = _kept(world.run(set_image("web:2")))
    assert U.undo_change(world.clients, NS, change)[0]
    assert world.server.get("deployments", "web")["spec"]["brandNew"] == {"field": 1}


def test_a_headless_service_comes_back_headless(monkeypatch):
    svc = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "db"}, "spec": {"clusterIP": "None", "clusterIPs": ["None"],
           "selector": {"app": "db"}, "ports": [{"port": 5432}]}}
    world = World(monkeypatch, ("services", svc))
    (change,) = _kept(world.run(lambda s: s.objects.pop(("services", "db"))))
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok and world.server.get("services", "db")["spec"]["clusterIP"] == "None", said


def test_a_deleted_service_gets_its_address_back_or_it_is_said(monkeypatch):
    world = World(monkeypatch, SVC)
    (change,) = _kept(world.run(lambda s: s.objects.pop(("services", "web"))))
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok and world.server.get("services", "web")["spec"]["clusterIP"] == "10.0.0.7" and "address" not in said, said
    world.server.objects.pop(("services", "web"))
    world.server.taken = {"10.0.0.7"}
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok and "clusterIP" not in world.server.get("services", "web")["spec"], said
    assert "it has another address now (it was 10.0.0.7)" in said
