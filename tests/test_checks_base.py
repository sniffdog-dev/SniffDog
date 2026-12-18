"""The runner and helpers every cluster check is built on (backend/harness/checks/base.py)."""

import pytest

from backend.harness.checks import base
from backend.harness.checks.base import Finding, Snapshot, check, run, selects


@pytest.fixture
def checks(monkeypatch):
    own: dict = {}
    monkeypatch.setattr(base, "_CHECKS", own)
    monkeypatch.setattr(base, "all_checks", lambda: own)
    return own


def finding(**kw):
    return Finding(**{"check": "x", "area": "dns", "severity": "broken", "ref": "a", "title": "t", "cause": "c",
                      "next_step": "n", **kw})


def test_findings_come_worst_first_and_by_area(checks):
    @check("dns")
    def one(snap):
        return [finding(severity="notice", ref="n"), finding(ref="d")]

    @check("nodes")
    def two(snap):
        return [finding(area="nodes", ref="small", affects=1), finding(area="nodes", ref="big", affects=9)]

    r = run(Snapshot())
    assert [f.ref for f in r.findings] == ["big", "small", "d", "n"] and r.checked == {"dns": 1, "nodes": 1}
    assert [f.ref for f in run(Snapshot(), only=["dns"]).findings] == ["d", "n"]


def test_what_could_not_be_read_is_not_checked_never_fine(checks):
    @check("dns", needs=("pods", "services"))
    def needy(snap):
        return []

    r = run(Snapshot(objects={"services": []}, missing={"pods": "no permission"}))
    assert r.checked == {} and r.not_checked == [{"check": "needy", "area": "dns", "why": "pods: no permission"}]
    assert run(Snapshot(objects={"services": [], "pods": []})).not_checked == []


def test_a_broken_check_costs_only_itself(checks):
    @check("dns")
    def broken(snap):
        raise KeyError("status")

    @check("nodes")
    def fine(snap):
        return [finding(area="nodes")]

    r = run(Snapshot())
    assert len(r.findings) == 1 and r.not_checked[0]["why"] == "the check failed: KeyError"


def test_a_check_must_name_a_known_area_and_resource(checks):
    with pytest.raises(ValueError):
        check("weather")
    with pytest.raises(ValueError):
        check("dns", needs=("secrets",))


def test_secrets_are_never_read():
    assert not any("secret" in path for path, _ in base.RESOURCES.values())


def test_selectors():
    labels = {"app": "web", "tier": "front"}
    assert selects({"app": "web"}, labels) and not selects({"app": "api"}, labels)
    assert selects({"matchLabels": {}}, labels) and selects({}, labels) and not selects(None, labels)
    for op, values, want in (("In", ["front"], True), ("NotIn", ["front"], False), ("Exists", None, True),
                             ("DoesNotExist", None, False)):
        assert selects({"matchExpressions": [{"key": "tier", "operator": op, "values": values}]}, labels) is want


def test_events_are_filtered_and_newest_first():
    def event(at, **kw):
        return {"involvedObject": {"kind": "Node", "name": "n1"}, "reason": "Rebooted", "lastTimestamp": at, **kw}

    snap = Snapshot(now=base.ts("2026-12-18T12:00:00Z"), objects={"events": [
        event("2026-12-18T11:30:00Z"), event("2026-12-18T11:50:00Z"), event("2026-12-18T09:00:00Z"),
        event("2026-12-18T11:40:00Z", reason="Other")]})
    got = base.events_about(snap, kind="Node", name="n1", reasons=["Rebooted"])
    assert [e["lastTimestamp"][11:16] for e in got] == ["11:50", "11:30"]


def test_samples_skip_what_is_not_a_number():
    snap = Snapshot(metrics={"dns_p99": [{"metric": {"a": "b"}, "value": [0, "0.5"]}, {"metric": {}, "value": [0, "NaN"]},
                                         {"metric": {}}]})
    assert base.samples(snap, "dns_p99") == [({"a": "b"}, 0.5)] and base.samples(snap, "api_p99") == []


def test_a_check_that_lives_on_metrics_says_when_there_are_none(checks):
    @check("network", metrics=("node_conntrack",))
    def conntrack(snap):
        return []

    r = run(Snapshot())
    assert r.checked == {} and r.not_checked == [{"check": "conntrack", "area": "network", "why": base.NO_METRICS}]
    assert run(Snapshot(metrics={"node_conntrack": []})).checked == {"network": 1}
    with pytest.raises(ValueError):
        check("network", metrics=("weather",))


def test_every_check_that_only_reads_metrics_says_so():
    """Without Prometheus these must count as not checked. A check with neither needs nor metrics can't say it was blind."""
    assert [c.name for c in base.all_checks().values() if not c.needs and not c.metrics] == []


def test_a_check_can_need_the_api_servers_own_health(checks):
    @check("control_plane", needs=("health",))
    def healthz(snap):
        return []

    assert run(Snapshot()).not_checked == [{"check": "healthz", "area": "control_plane", "why": "health: not read"}]
    assert run(Snapshot(health={"ping": "ok"})).checked == {"control_plane": 1}
