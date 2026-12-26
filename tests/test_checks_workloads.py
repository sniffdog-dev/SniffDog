"""Containers that keep dying although their Deployment looks fine."""

import datetime as dt

from sniffdog_check.checks.base import Snapshot, run

NOW = 1_800_000_000.0


def at(ago):
    return dt.datetime.fromtimestamp(NOW - ago, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def pod(name, *, reason="OOMKilled", code=137, restarts=4, ago=120, looping=False, owner="checkout-7d6ddbf4f9", kind="ReplicaSet", limit="256Mi"):
    state = {"waiting": {"reason": "CrashLoopBackOff"}} if looping else {"running": {"startedAt": at(ago)}}
    died = {"lastState": {"terminated": {"reason": reason, "exitCode": code, "finishedAt": at(ago)}}} if restarts else {}
    return {"metadata": {"name": name, "namespace": "shop", "creationTimestamp": at(9000), "ownerReferences": [{"kind": kind, "name": owner, "controller": True}]},
            "spec": {"nodeName": "n1", "containers": [{"name": "app", "resources": {"limits": {"memory": limit}}}]},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                       "containerStatuses": [{"name": "app", "ready": not looping, "restartCount": restarts, "state": state, **died}]}}


RS = {"metadata": {"name": "checkout-7d6ddbf4f9", "namespace": "shop", "ownerReferences": [{"kind": "Deployment", "name": "checkout", "controller": True}]}}


def found(*pods, events=()):
    report = run(Snapshot(now=NOW, objects={"pods": list(pods), "replicasets": [RS], "events": list(events)}), ["workloads"])
    assert not report.not_checked
    return report.findings


def test_memory_kills_of_every_replica():
    (f,) = found(pod("checkout-7d6ddbf4f9-a"), pod("checkout-7d6ddbf4f9-b"))
    assert f.title == "shop/checkout: 2 pods of 2 run out of memory (limit 256Mi) and are killed"
    assert f.ref == "shop/deployment/checkout" and f.severity == "at_risk" and "Every replica" in f.cause
    assert f.command == "kubectl -n shop logs checkout-7d6ddbf4f9-a --previous" and f.affects == 8


def test_one_bad_pod_is_told_apart():
    (f,) = found(pod("checkout-7d6ddbf4f9-a"), pod("checkout-7d6ddbf4f9-b", restarts=0))
    assert "1 pod of 2" in f.title and "Only some of its pods" in f.cause


def test_a_crash_loop_is_broken():
    (f,) = found(pod("checkout-7d6ddbf4f9-a", reason="Error", code=1, looping=True, ago=9000))
    assert f.severity == "broken" and "exits with code 1 and is restarted" in f.title


def test_a_probe_that_kills_is_named():
    killed = {"metadata": {"namespace": "shop"}, "reason": "Unhealthy", "message": "Liveness probe failed: timeout", "lastTimestamp": at(60),
              "involvedObject": {"kind": "Pod", "namespace": "shop", "name": "checkout-7d6ddbf4f9-a"}}
    (f,) = found(pod("checkout-7d6ddbf4f9-a", reason="Error", code=137), events=[killed])
    assert "fails the liveness probe" in f.title


def test_what_is_over_or_happened_once_is_quiet():
    assert not found(pod("checkout-7d6ddbf4f9-a", ago=7200))
    assert not found(pod("checkout-7d6ddbf4f9-a", reason="Error", code=1, restarts=1))
    assert not found(pod("nightly-28", kind="Job", owner="nightly"))
