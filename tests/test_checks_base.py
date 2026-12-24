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
    assert r.checked == {} and r.not_checked == [{"check": "needy", "area": "dns", "why": "pods: no permission",
                                                  "unread": {"pods": "no permission"}}]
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

    assert run(Snapshot()).not_checked == [{"check": "healthz", "area": "control_plane", "why": "health: not read",
                                            "unread": {"health": "not read"}}]
    assert run(Snapshot(health={"ping": "ok"})).checked == {"control_plane": 1}


def test_a_root_cause_takes_in_what_follows_from_it(checks):
    @check("nodes", rank=10)
    def node_down(snap):
        return [finding(check="node_down", area="nodes", severity="at_risk", ref="node/n1", covers={"shop/pod/a", "shop/pod/b"})]

    @check("rollouts", rank=70)
    def stuck(snap):
        return [finding(check="stuck", area="rollouts", ref="shop/deployment/web", title="web is stuck", covers={"shop/pod/a"}),
                finding(check="stuck", area="rollouts", ref="shop/deployment/api", covers={"shop/pod/b", "shop/pod/other"}),
                finding(check="stuck", area="rollouts", ref="shop/deployment/blank")]

    r = run(Snapshot())
    assert [f.ref for f in r.findings] == ["node/n1", "shop/deployment/api", "shop/deployment/blank"]
    root = r.findings[0]
    assert root.severity == "broken"  # something that follows from it is failing now
    assert root.also == [{"check": "stuck", "ref": "shop/deployment/web", "title": "web is stuck", "severity": "broken"}]


def test_equal_ranks_never_fold_into_each_other(checks):
    @check("dns", rank=20)
    def one(snap):
        return [finding(ref="a", covers={"x/pod/1"})]

    @check("dns", rank=20)
    def two(snap):
        return [finding(ref="b", covers={"x/pod/1"})]

    assert len(run(Snapshot()).findings) == 2


def test_a_notice_is_no_root_cause(checks):
    """A hint must not swallow a failure: only something wrong can explain something wrong."""
    @check("dns", rank=1)
    def hint(snap):
        return [finding(ref="a", severity="notice", covers={"x/pod/1"})]

    @check("dns", rank=90)
    def real(snap):
        return [finding(ref="b", covers={"x/pod/1"})]

    assert len(run(Snapshot()).findings) == 2


def test_a_report_is_plain_json(checks):
    import json

    @check("dns")
    def one(snap):
        return [finding(covers={"x/pod/2", "x/pod/1"}, namespaces=["x"])]

    d = run(Snapshot()).to_dict()
    assert json.loads(json.dumps(d))["findings"][0]["covers"] == ["x/pod/1", "x/pod/2"]


def test_secrets_in_what_the_cluster_said_never_leave_the_report(checks):
    """A termination message can be the tail of a log (FallbackToLogsOnError)."""
    secret = "postgres://app:hunter2secret@db.shop:5432/app"

    @check("jobs")
    def failed(snap):
        return [finding(title=f"failed: {secret}", cause=secret, evidence=[f"it said {secret}"])]

    assert "hunter2secret" not in str(run(Snapshot()).to_dict())


def test_a_read_only_root_filesystem_is_not_a_full_disk():
    """Talos and other image-based systems mount / read-only and always 100% full."""
    for q in ("node_disk_available", "node_inodes_free"):
        assert 'unless node_filesystem_readonly{mountpoint="/"} == 1' in base.METRICS[q]


def test_a_check_can_find_out_that_it_cannot_judge(checks):
    @check("dns")
    def unknown(snap):
        raise base.NotChecked("no DNS workload was recognised")

    r = run(Snapshot())
    assert r.checked == {} and r.not_checked == [{"check": "unknown", "area": "dns", "why": "no DNS workload was recognised"}]


def test_looking_up_events_for_every_pod_is_quick():
    import time

    events = [{"involvedObject": {"kind": "Pod", "name": f"p{i % 5000}", "namespace": "a"}, "reason": "Failed",
               "lastTimestamp": "2026-12-18T11:50:00Z"} for i in range(20_000)]
    snap = Snapshot(now=base.ts("2026-12-18T12:00:00Z"), objects={"events": events})
    t = time.perf_counter()
    assert all(len(base.events_about(snap, kind="Pod", name=f"p{i}", namespace="a")) == 4 for i in range(1000))
    assert time.perf_counter() - t < 2


def test_streaming_requests_do_not_count_as_a_slow_api():
    assert 'subresource!~"proxy|log|exec|attach|portforward"' in base.METRICS["api_p99"]


def test_version_skew_is_not_checked_without_a_version():
    assert "version" in base.all_checks()["node_version_skew"].needs
    r = run(Snapshot(objects={k: [] for k in base.RESOURCES}), only=["nodes"])
    assert {"check": "node_version_skew", "area": "nodes", "why": "version: not read", "unread": {"version": "not read"}} in r.not_checked


def test_two_causes_can_explain_a_finding_together(checks):
    @check("scheduling", rank=30)
    def causes(snap):
        return [finding(check="causes", ref="one", covers={"a/pod/1"}), finding(check="causes", ref="two", covers={"a/pod/2", "a/pod/3"})]

    @check("rollouts", rank=70)
    def stuck(snap):
        return [finding(check="stuck", ref="web", covers={"a/pod/1", "a/pod/2", "a/pod/3"}),
                finding(check="stuck", ref="api", covers={"a/pod/1", "a/pod/9"})]

    found = run(Snapshot()).findings
    assert sorted(f.ref for f in found) == ["api", "one", "two"]
    assert [a["ref"] for f in found if f.ref == "two" for a in f.also] == ["web"]  # under the one that explains most


def test_every_metric_a_check_reads_is_one_we_ask_prometheus_for():
    import pathlib
    import re

    files = list(pathlib.Path(base.__file__).parent.glob("*.py"))
    if not files:
        pytest.skip("a compiled Sniffdog has no source to read")
    source = "".join(p.read_text(encoding="utf-8") for p in files)
    read = set(re.findall(r'samples\(\s*snap,\s*"(\w+)"', source)) | set(re.findall(r'metrics\.get\("(\w+)"', source))
    assert read and read <= set(base.METRICS), read - set(base.METRICS)


def test_masking_keeps_what_a_registry_or_api_server_says():
    from backend.harness.redaction import redact_text

    for said in ("pull access denied: unauthorized: authentication required", "Unauthorized: token expired for user x"):
        assert redact_text(said)[0].split(":")[-1] == said.split(":")[-1], said
    for secret in ("auth: c2VjcmV0", "X-Auth-Token: abc123", "basic_auth=user1", "proxy-authorization=zzz9"):
        assert "[REDACTED]" in redact_text(secret)[0], secret


def test_every_area_has_its_checks_in_the_released_program_too():
    """This also runs against the compiled build: an area that is missing there would look like a healthy one."""
    found = base.all_checks()
    assert {c.area for c in found.values()} == set(base.AREAS) and len(found) >= 88


def test_a_part_does_not_pass_for_the_whole():
    """The pods of one namespace say nothing about cluster DNS, and nothing about how full a node is."""
    @check("dns", needs=("pods",))
    def one_dns(snap):
        return []

    @check("rollouts", needs=("pods",))
    def one_rollout(snap):
        return []

    @check("nodes", needs=("pods", "nodes"))
    def one_node(snap):
        return []

    try:
        part = Snapshot(objects={"pods": [], "nodes": []}, only=("shop",), partial={"pods"})
        mine = [n["check"] for n in run(part).not_checked if n["check"].startswith("one_")]
        assert sorted(mine) == ["one_dns", "one_node"]
        assert "pods in other namespaces: no permission" in [n["why"] for n in run(part).not_checked if n["check"] == "one_dns"]
        system = Snapshot(objects={"pods": [], "nodes": []}, only=("kube-system",), partial={"pods"})
        assert "one_dns" not in [n["check"] for n in run(system).not_checked]
    finally:
        for name in ("one_dns", "one_rollout", "one_node"):
            base._CHECKS.pop(name, None)
