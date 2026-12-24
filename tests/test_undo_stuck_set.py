"""A StatefulSet waits for a broken pod before it replaces any. An undo that only puts the template back never reaches it."""

import pytest

from backend.harness import kube
from backend.harness import undo as U

from .harness_helpers import FakeClock
from .kube_controllers import Http, MovingCluster, leaving, ready, stateful_set


@pytest.fixture
def tried(monkeypatch):
    """What `sniffdog try` knows after `kubectl set image` broke the last pod of three, and 60 seconds have passed."""
    clock = FakeClock()
    cluster = MovingCluster(clock)
    cluster.why_broken = lambda spec: "CrashLoopBackOff" if "broken" in spec["containers"][0]["image"] else None
    obj = stateful_set("db", 3)
    cluster.add("statefulset", {"apiVersion": "apps/v1", "kind": "StatefulSet", **obj})
    clock.t += 60
    http = Http(cluster)
    monkeypatch.setattr(kube, "get_json", http.get_json)
    monkeypatch.setattr(kube, "request", http.request)
    monkeypatch.setattr(U.time, "sleep", lambda s: setattr(clock, "t", clock.t + s))
    clients = U.Clients(apps=cluster.apps, core=cluster.core, batch=cluster.batch, rbac=cluster.rbac, version=lambda: "v1.34.1", api=object())
    before = U.snapshot_others(clients, "shop")
    pod = cluster.get("statefulset", "db")["spec"]["template"]["spec"]["containers"][0]
    cluster.patch("statefulset", "db", "shop", {"spec": {"template": {"spec": {"containers": [{**pod, "image": "shop/broken:3"}]}}}})
    (change,) = U.diff_others(before, U.snapshot_others(clients, "shop"))
    return clock, cluster, clients, change


def images(cluster):
    return {n: (p["spec"]["containers"][0]["image"], ready(p)) for n, p in cluster.pods_of("statefulset/db").items()}


FINE = {f"db-{i}": ("shop/db:2.0", True) for i in range(3)}


def test_an_undo_by_hand_takes_the_broken_pod_out_of_the_way(tried):
    clock, cluster, clients, change = tried
    clock.t += 60
    assert images(cluster)["db-2"] == ("shop/broken:3", False)
    ok, said = U.undo_change(clients, "shop", change)
    assert ok and "db-2 was broken and held it up, so it was deleted" in said, said
    clock.t += 30
    assert images(cluster) == FINE


def rings(cluster):
    """The clock's two jobs, in the unlucky order: the one that takes the pod away waits until the set is as it was."""
    restore, free = sorted(name for kind, _, name in cluster.objects if kind == "cronjob")
    assert cluster.batch.fire(free) is not None  # and is tried again
    assert cluster.batch.fire(restore) is None
    return cluster.batch.fire(free)


def test_the_clock_in_the_cluster_does_the_same_and_may_delete_no_other_pod(tried):
    clock, cluster, clients, change = tried
    armed, why, _ = U.arm_cluster_timer(clients, "ch_abc234", "shop", [change], 2_000_000_000, "kubectl set image ...")
    assert armed, why
    clock.t += 600
    assert images(cluster)["db-2"] == ("shop/broken:3", False)
    (role,) = [o for (kind, _, _), o in cluster.objects.items() if kind == "role"]
    (may,) = [r for r in role["rules"] if "pods" in r["resources"] and "delete" in r["verbs"]]
    assert may["resourceNames"] == ["db-2"]
    assert rings(cluster) is None
    clock.t += 30
    assert images(cluster) == FINE


def test_a_set_that_is_well_loses_no_pod_to_an_undo(tried):
    clock, cluster, clients, change = tried
    cluster.why_broken = lambda spec: None
    clock.t += 200
    assert set(images(cluster).values()) == {("shop/broken:3", True)}  # it was fine, and it is not wanted
    ok, said = U.undo_change(clients, "shop", change)
    assert ok and said == "statefulset/db restored"
    clock.t += 200
    assert images(cluster) == FINE


def test_who_may_not_delete_pods_still_gets_a_clock(tried, monkeypatch):
    clock, cluster, clients, change = tried
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group="", namespace="": resource != "pods")
    armed, why, _ = U.arm_cluster_timer(clients, "ch_abc234", "shop", [change], 2_000_000_000, "kubectl set image ...")
    assert armed, why
    (role,) = [o for (kind, _, _), o in cluster.objects.items() if kind == "role"]
    assert not any("pods" in r["resources"] for r in role["rules"])


def one_at_a_time(cluster, name):
    """From here on no pod of this set may be stopped, by anyone, while another one is away or not ready. Returns which are."""
    stop, stopped = cluster._stop, []

    def careful(pod):
        pods = cluster.pods_of(name)
        if pod["metadata"]["name"] in pods and not leaving(pod):
            others = {n: ready(p) and not leaving(p) for n, p in pods.items() if n != pod["metadata"]["name"]}
            wanted = cluster.objects[("statefulset", "shop", name.split("/")[1])]["spec"]["replicas"]
            assert all(others.values()) and len(others) == wanted - 1, (pod["metadata"]["name"], others)
            stopped.append(pod["metadata"]["name"])
        return stop(pod)

    cluster._stop = careful
    return stopped


def test_the_clock_that_rings_in_the_middle_of_a_rollout_takes_no_second_pod_away(tried):
    """The new version is fine and still on its way: the last pod runs it, and the one before it is just coming up."""
    clock, cluster, clients, change = tried
    cluster.why_broken = lambda spec: None
    cluster.starts_in = 90.0
    armed, why, _ = U.arm_cluster_timer(clients, "ch_abc234", "shop", [change], 2_000_000_000, "kubectl set image ...")
    assert armed, why
    while images(cluster).get("db-2") != ("shop/broken:3", True) or images(cluster).get("db-1", ("", True))[1]:
        clock.t += 5
    deleted = one_at_a_time(cluster, "statefulset/db")
    assert rings(cluster) is None
    clock.t += 600
    assert images(cluster) == FINE and "db-2" in deleted


def test_the_clock_gives_up_rather_than_take_a_second_pod_away(tried):
    clock, cluster, clients, change = tried
    armed, why, _ = U.arm_cluster_timer(clients, "ch_abc234", "shop", [change], 2_000_000_000, "kubectl set image ...")
    clock.t += 60
    assert images(cluster)["db-2"] == ("shop/broken:3", False)
    cluster.why_not = lambda pod: "CrashLoopBackOff" if pod["metadata"]["name"] == "db-0" else None  # for a reason of its own
    clock.t += 10
    assert not images(cluster)["db-0"][1] and not images(cluster)["db-2"][1]
    deleted = one_at_a_time(cluster, "statefulset/db")
    assert "timed out" in rings(cluster) and deleted == []
    assert cluster.get("statefulset", "db")["spec"]["template"]["spec"]["containers"][0]["image"] == "shop/db:2.0"  # it is restored all the same


def test_an_undo_by_hand_says_when_the_broken_pod_has_to_wait_for_another_one(tried):
    clock, cluster, clients, change = tried
    clock.t += 60
    assert images(cluster)["db-2"] == ("shop/broken:3", False)
    cluster.why_not = lambda pod: "CrashLoopBackOff" if pod["metadata"]["name"] == "db-0" else None
    clock.t += 10
    stopped = one_at_a_time(cluster, "statefulset/db")
    ok, said = U.undo_change(clients, "shop", change)
    assert ok and "statefulset/db restored" in said and "once the others are ready, delete db-2" in said and stopped == [], said
