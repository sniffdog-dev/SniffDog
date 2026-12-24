"""Some databases are set to lose their disks with their pods. An undo would bring them back empty: so `try` does not run such a
command, never calls it undone, and never deletes a disk that was there before. No tested fix takes their pods away either."""

import copy

import pytest

from backend.harness import kube, reach, volumes
from backend.harness import undo as U
from backend.harness.contract import Action, ActionKind

from .kube_controllers import stateful_set as pretend_set
from .test_kinds import rig, run
from .test_parts import env_level
from .test_try_reach import world  # noqa: F401 - a fixture
from .test_try_timer import NS
from .test_try_words import Scene, scene, touched  # noqa: F401 - fixtures


def db(replicas=2, deleted="Delete", scaled="Retain", release="", **spec):
    return {"apiVersion": "apps/v1", "kind": "StatefulSet",
            "metadata": {"name": "db", "namespace": NS, "labels": {}, "annotations": {"meta.helm.sh/release-name": release} if release else {}},
            "spec": {"replicas": replicas, "serviceName": "db", "persistentVolumeClaimRetentionPolicy": {"whenDeleted": deleted, "whenScaled": scaled},
                     "volumeClaimTemplates": [{"metadata": {"name": "data"}}],
                     "template": {"metadata": {"labels": {"app": "db"}}, "spec": {"containers": [{"name": "db", "image": "pg:16"}]}}, **spec}}


def claim(name, *owners, controller=None, **notes):
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {
        "name": name, "namespace": NS, "annotations": notes, "ownerReferences": [{"uid": o, "controller": o == controller} for o in owners]}}


# ── which disks go ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("obj, listed, goes", [
    (db(), ["data-db-0", "data-db-1", "data-db-7", "other"], ["data-db-0", "data-db-1"]),  # 7 is from an earlier, larger one: it stays
    (db(deleted="Retain"), ["data-db-0", "data-db-1"], []),
    (db(ordinals={"start": 5}), ["data-db-0", "data-db-5", "data-db-6"], ["data-db-5", "data-db-6"]),
    (db(3), None, ["data-db-0", "data-db-1", "data-db-2"])])  # this account may not see them: what the set says has to do
def test_a_set_takes_the_disks_of_its_pods_with_it(obj, listed, goes):
    known = None if listed is None else volumes.claims([claim(n) for n in listed])
    assert volumes.gone_with(obj, "u1", known) == goes


def test_a_set_without_pods_still_takes_the_disks_that_are_tied_to_it():
    """Scaled to nothing for maintenance, then deleted: its disks go all the same."""
    known = volumes.claims([claim("data-db-0", "u1"), claim("data-db-1", "u1"), claim("data-db-2", "somebody")])
    assert volumes.gone_with(db(0), "u1", known) == ["data-db-0", "data-db-1"]


def test_a_claim_that_an_operator_looks_after_is_left_alone_by_the_set():
    known = volumes.claims([claim("data-db-0", "operator", controller="operator"), claim("data-db-1")])
    assert volumes.gone_with(db(), "u1", known) == ["data-db-1"]


@pytest.mark.parametrize("obj, replicas, goes", [
    (db(3, scaled="Delete"), 1, ["data-db-1", "data-db-2"]), (db(3, scaled="Delete"), 3, []), (db(3, scaled="Delete"), 5, []), (db(3), 1, []),
    (db(3, scaled="Delete", ordinals={"start": 2}), 1, ["data-db-3", "data-db-4"])])
def test_fewer_pods_take_their_disks_with_them_where_the_set_says_so(obj, replicas, goes):
    assert volumes.gone_with_pods(obj, replicas) == goes


# ── what kubectl can say before ──────────────────────────────────────────────

@pytest.mark.parametrize("argv, deletes, orphans, pods", [
    ("delete sts db", True, False, None), ("delete sts db --cascade=orphan", True, True, None), ("delete sts db --cascade=false", True, True, None),
    ("replace --force -f db.yaml", True, False, None), ("scale sts db --replicas=1", False, False, 1), ("scale sts db --replicas 1", False, False, 1),
    ("scale sts db --current-replicas 2 --replicas 1", False, False, 1), ("apply -f db.yaml", False, False, 2), ("edit sts db", False, False, None)])
def test_a_command_says_what_it_deletes_and_how_many_pods_are_left(world, argv, deletes, orphans, pods):  # noqa: F811
    r = world.ask(*argv.split(), says=[db(2)])
    assert (r.deletes, r.orphans, [t.pods for t in r.objects]) == (deletes, orphans, [pods])


# ── nothing is run whose undo would be empty ─────────────────────────────────

SET = {"kind": "StatefulSet", "name": "db", "version": "apps/v1"}


def will(*objects, pods=None, **how):
    found = [touched(**o) for o in objects]
    for t in found:
        t.pods = pods
    return reach.Reach(True, found, **how)


@pytest.fixture
def shop(scene):  # noqa: F811
    server = scene.world.server
    server.put("statefulsets", db())
    uid = server.get("statefulsets", "db")["metadata"]["uid"]
    for n in range(2):
        server.put("persistentvolumeclaims", claim(f"data-db-{n}", uid))
    scene.uid = uid
    return scene


def again(shop, **how):
    shop.world.server.edit("statefulsets", "db", lambda o: o.update(spec=db(**how)["spec"]))


def deletes_it(server):
    """As the controllers do it: what is tied to the set goes with it."""
    uid = server.objects.pop(("statefulsets", "db"))["metadata"]["uid"]
    for (plural, name), o in list(server.objects.items()):
        if plural == "persistentvolumeclaims" and uid in [r["uid"] for r in o["metadata"].get("ownerReferences") or []]:
            del server.objects[(plural, name)]


def there(shop, plural="statefulsets"):
    return sorted(n for p, n in shop.world.server.objects if p == plural)


def test_a_database_that_takes_its_disks_with_it_is_not_deleted_on_a_timer(shop):
    shop.will, shop.command = will(SET, deletes=True), deletes_it
    out = shop.go(command=("kubectl", "delete", "statefulset", "db"))
    assert shop.exit == 2 and there(shop) == ["db"] and not U.all_records(5)
    assert "this deletes statefulset/db and, with it, its disks data-db-0 and data-db-1. No undo brings back what is on a disk, so nothing was run" in out
    assert "set whenDeleted in its persistentVolumeClaimRetentionPolicy to Retain first" in out and "run it without sniffdog" in out


def test_with_disks_that_stay_it_is_deleted_and_comes_back(shop):
    again(shop, deleted="Retain")
    for n in range(2):
        shop.world.server.put("persistentvolumeclaims", claim(f"data-db-{n}"))
    shop.will, shop.command = will(SET, deletes=True), deletes_it
    out = shop.go("--for", "1m", command=("kubectl", "delete", "statefulset", "db"))
    assert "statefulset/db deleted" in out and there(shop) == ["db"] and "disk" not in out


def test_a_set_that_leaves_its_pods_and_disks_behind_comes_back_to_them(shop):
    def lets_go(server):
        del server.objects[("statefulsets", "db")]
        for n in range(2):
            server.put("persistentvolumeclaims", claim(f"data-db-{n}"))

    shop.will, shop.command = will(SET, deletes=True, orphans=True), lets_go
    out = shop.go("--for", "1m", command=("kubectl", "delete", "statefulset", "db", "--cascade=orphan"))
    assert shop.exit == 0 and there(shop) == ["db"] and "no undo for" not in out


@pytest.mark.parametrize("pods, runs", [(1, False), (4, True)])
def test_pods_that_take_their_disks_with_them_are_not_taken_away_on_a_timer(shop, pods, runs):
    again(shop, scaled="Delete")
    shop.will = will(SET, pods=pods)
    shop.command = lambda s: s.edit("statefulsets", "db", lambda o: o["spec"].update(replicas=pods))
    out = shop.go("--for", "1m", command=("kubectl", "scale", "statefulset", "db", f"--replicas={pods}"))
    assert ("takes pods away from statefulset/db and, with them, the disk data-db-1" in out and "set whenScaled in" in out) != runs
    assert (shop.exit == 2) != runs and shop.world.server.get("statefulsets", "db")["spec"]["replicas"] == 2


def test_a_disk_that_a_file_names_is_not_deleted_beside_a_deployment(shop):
    shop.will = will({"kind": "Deployment", "name": "web", "version": "apps/v1"}, {"kind": "PersistentVolumeClaim", "name": "files", "version": "v1"},
                     deletes=True)
    out = shop.go(command=("kubectl", "delete", "-f", "web.yaml"))
    assert shop.exit == 2 and "this deletes persistentvolumeclaim/files. No undo brings back" in out and shop.image == "web:1"


@pytest.mark.parametrize("notes, runs", [({"meta.helm.sh/release-name": "db"}, False),
                                         ({"meta.helm.sh/release-name": "db", "helm.sh/resource-policy": "keep"}, True),
                                         ({"meta.helm.sh/release-name": "other"}, True)])
def test_a_release_is_not_uninstalled_together_with_its_disks(shop, notes, runs):
    shop.world.server.put("persistentvolumeclaims", claim("files", **notes))
    shop.will, shop.command = reach.Reach(), lambda s: s.objects.pop(("services", "web"))
    out = shop.go("--for", "1m", command=("helm", "uninstall", "db", "-n", "shop"))
    assert ("this deletes persistentvolumeclaim/files" in out) != runs and (shop.exit == 2) != runs


def test_nor_with_a_set_that_takes_them_with_it(shop):
    shop.world.server.put("statefulsets", db(release="db"))
    shop.will, shop.command = reach.Reach(), deletes_it
    out = shop.go(command=("helm", "uninstall", "db", "-n", "shop"))
    assert shop.exit == 2 and "deletes statefulset/db and, with it, its disks" in out and there(shop) == ["db"]


# ── a script can't say before what it does ───────────────────────────────────

def test_a_database_whose_disks_are_gone_is_never_called_undone(shop):
    def script(server):
        deletes_it(server)
        server.edit("configmaps", "cfg", lambda o: o["data"].update(MODE="new"))

    shop.will, shop.command = reach.Reach(), script
    out = shop.go("--for", "1m", command=("./clean-up.sh",))
    assert "no undo for statefulset/db (its disks data-db-0 and data-db-1 went with it, and it would come back empty)" in out
    assert "it would come back empty) (" not in out
    assert there(shop) == [] and shop.world.server.get("configmaps", "cfg")["data"]["MODE"] != "new"  # the rest is put back
    assert [c["name"] for c in shop.rec["changes"]] == ["cfg"] and "cfg: key MODE changed; no undo for statefulset/db reverted" in shop.say()


def test_disks_that_it_found_are_not_deleted_by_the_undo(shop):
    """A set made again over the disks of an earlier one takes them over: deleting it would delete them."""
    server = shop.world.server
    del server.objects[("statefulsets", "db")]
    shop.will, shop.command = will(SET), lambda s: s.put("statefulsets", db())
    out = shop.go("--for", "1m", command=("kubectl", "apply", "-f", "db.yaml"))
    assert there(shop) == ["db"] and "an undo would delete its disks data-db-0 and data-db-1, which it has found here" in out


def test_a_new_set_with_new_disks_goes_again(shop):
    server = shop.world.server
    deletes_it(server)
    shop.will, shop.command = will(SET), lambda s: s.put("statefulsets", db())
    out = shop.go("--for", "1m", command=("kubectl", "apply", "-f", "db.yaml"))
    assert there(shop) == [] and "no undo for" not in out


def test_pods_that_a_script_took_away_come_back_and_their_disks_do_not(shop):
    again(shop, scaled="Delete")

    def script(server):
        server.edit("statefulsets", "db", lambda o: o["spec"].update(replicas=1))
        del server.objects[("persistentvolumeclaims", "data-db-1")]

    shop.will, shop.command = reach.Reach(), script
    out = shop.go("--for", "1m", command=("./smaller.sh",))
    assert "no undo for what was on the disk data-db-1, deleted with the pods they belonged to" in out
    assert shop.world.server.get("statefulsets", "db")["spec"]["replicas"] == 2


def test_who_may_not_see_disks_hears_what_the_set_says(shop, monkeypatch):
    real = kube.get_json

    def refuses(api, path, **kw):
        if "persistentvolumeclaims" in path:
            raise kube.ApiError(403, "forbidden", {})
        return real(api, path, **kw)

    monkeypatch.setattr(kube, "get_json", refuses)
    shop.will = will(SET, deletes=True)
    assert "its disks data-db-0 and data-db-1" in shop.go(command=("kubectl", "delete", "statefulset", "db")) and shop.exit == 2


# ── a tested fix ─────────────────────────────────────────────────────────────

def why_not(replicas, claims=(), may_see=True, **how):
    ref, _, cluster, _ = rig(copy.deepcopy(pretend_set("db", 3)), level=env_level, nodes=["node-0", "node-1", "node-2", "node-3"])
    found = cluster.objects[("statefulset", "shop", "db")]
    found["spec"].update(volumeClaimTemplates=[{"metadata": {"name": "data"}}],
                         persistentVolumeClaimRetentionPolicy={"whenDeleted": "Retain", "whenScaled": "Delete", **how})
    ex = ref.harness.executor

    def listed(ns):
        if not may_see:
            raise PermissionError("forbidden")
        return {"items": [claim(n) for n in claims]}

    ex._core.list_namespaced_persistent_volume_claim = listed
    return run(ex.scaled_by(Action(kind=ActionKind.SCALE_DEPLOYMENT, namespace="shop", target="statefulset/db", params={"replicas": replicas})))


def test_no_fix_takes_pods_away_with_their_disks():
    said = why_not(1)
    assert "with fewer pods StatefulSet shop/db loses the disks of the others (data-db-1 and data-db-2)" in said
    assert "no rollback brings back what is on a disk" in said and "to Retain first" in said
    assert why_not(1, whenScaled="Retain") is None and why_not(4) is None


def test_no_rollback_deletes_a_disk_that_was_there_before():
    assert "old disks wait there for the new pods" in why_not(4, claims=["data-db-3"]) and "(data-db-3)" in why_not(4, claims=["data-db-3"])
    assert "old disks may wait there" in why_not(4, may_see=False)
