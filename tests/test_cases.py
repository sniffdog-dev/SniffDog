"""What a tested fix teaches leaves the machine in fixed words only, and only once the person was told."""

import ast
import json
from pathlib import Path

import pytest

from backend.harness import Action, ActionKind, FixMemory, cases
from backend.harness.casualties import CONFIG, PULL
from backend.harness.contract import (ConfigMapPatch, ContainerPatch, Expectation, FixContract, NetworkPolicyPatch, QuotaPatch,
                                      SchedulingPatch, ServicePatch, StrategyPatch)
from backend.harness.health import assess
from backend.harness.referee import Submission
from backend.harness.undo import STUCK
from sniffdog import backends, hello, telemetry

from .test_resolved import broken, contract, harness, patch, run

SECRET = "acme-payments"  # stands for every name and value of a company: it must never appear in a case


def fix(*actions, failure="unknown", metric="error_rate"):
    return FixContract(incident_id="p1", entity_id=f"k8s/{SECRET}/{SECRET}", failure_type=failure, hypothesis=f"{SECRET} is broken",
                       source="agent", source_ref=f"agent:{SECRET}", actions=list(actions),
                       expectations=[Expectation(metric=metric, comparator="drop_pct", value=15, within_seconds=60)])


def act(kind, **kw):
    return Action(kind=kind, target=SECRET, namespace=SECRET, description=f"for {SECRET}", **kw)


def container(**kw):
    return act(ActionKind.PATCH_CONTAINER, container_patch=ContainerPatch(container="app", **kw))


def spec(**kw):
    """The snapshot of a container change: the container as it was."""
    return {"pod_spec": {"containers": [{"name": "app", "image": f"{SECRET}:1", **kw}]}}


HTTP = {"httpGet": {"path": "/ready", "port": 8080}, "initialDelaySeconds": 5, "periodSeconds": 10}
LIMITS = {"resources": {"limits": {"memory": "256Mi", "cpu": "500m"}, "requests": {"memory": "2Gi"}}}

CHANGES = [
    # the change, how it was before, the word for it, how many times larger, the reason it points to
    (act(ActionKind.PATCH_MEMORY_LIMIT, params={"increase_pct": 50}), {"memory_limits": {"app": "200Mi"}, "to": "300Mi"},
     "memory_limit_up", 1.5, "memory_limit_low"),
    (container(resources={"limits": {"memory": "512Mi"}}), spec(**LIMITS), "memory_limit_up", 2.0, "memory_limit_low"),
    (container(resources={"limits": {"memory": "128Mi"}}), spec(**LIMITS), "memory_limit_down", 0.5, "other"),
    (container(resources={"limits": {"memory": "512Mi"}}), spec(), "memory_limit_set", None, "other"),
    (container(resources={"limits": {"cpu": "1"}}), spec(**LIMITS), "cpu_limit_up", 2.0, "cpu_limit_low"),
    (container(resources={"requests": {"memory": "1Gi"}}), spec(**LIMITS), "memory_request_down", 0.5, "requests_too_high"),
    (act(ActionKind.SCALE_DEPLOYMENT, params={"delta": 1}), {"replicas": 2, "to": 3}, "replicas_up", 1.5, "too_few_replicas"),
    (act(ActionKind.SCALE_DEPLOYMENT, params={"replicas": 1}), {"replicas": 4, "to": 1}, "replicas_down", 0.25, "other"),
    (act(ActionKind.RESTART_DEPLOYMENT), {}, "restart", None, "stuck_until_restart"),
    (act(ActionKind.ROLLBACK_DEPLOYMENT, params={"revision": 3}), {}, "rollback", None, "bad_release"),
    (container(image=f"{SECRET}:2"), spec(), "image", None, "bad_release"),
    (container(env={SECRET: SECRET}), spec(), "env", None, "missing_env"),
    (container(env={"URL": SECRET}), spec(env=[{"name": "URL", "value": "x"}]), "env", None, "bad_env_value"),
    (container(command=[SECRET]), spec(), "command", None, "bad_command"),
    (container(args=[SECRET]), spec(), "args", None, "bad_args"),
    (container(probes={"readiness": {"http_get": {"path": "/ready", "port": 9090}}}), spec(readinessProbe=HTTP),
     "readiness_probe", None, "probe_port"),
    (container(probes={"readiness": {"http_get": {"path": f"/{SECRET}", "port": 8080}}}), spec(readinessProbe=HTTP),
     "readiness_probe", None, "probe_path"),
    (container(probes={"liveness": {"http_get": {"path": "/ready", "port": 8080}, "initial_delay_seconds": 60}}),
     spec(livenessProbe=HTTP), "liveness_probe", None, "liveness_early"),
    (container(probes={"liveness": {"http_get": {"path": "/ready", "port": 8080}, "initial_delay_seconds": 5, "timeout_seconds": 9}}),
     spec(livenessProbe=HTTP), "liveness_probe", None, "probe_timeout"),
    (container(probes={"startup": {"tcp_port": 8080}}), spec(), "startup_probe", None, "liveness_early"),
    (act(ActionKind.PATCH_SCHEDULING, scheduling=SchedulingPatch(node_selector={SECRET: SECRET})), {}, "node_selector", None,
     "node_selector_mismatch"),
    (act(ActionKind.PATCH_SCHEDULING, scheduling=SchedulingPatch(tolerations=[{"key": SECRET, "operator": "Exists"}])), {},
     "tolerations", None, "untolerated_taint"),
    (act(ActionKind.PATCH_STRATEGY, strategy=StrategyPatch(type="Recreate")), {}, "rollout_strategy", None, "rollout_settings"),
    (act(ActionKind.PATCH_SERVICE, service=ServicePatch(name=SECRET, selector={"app": SECRET})), {}, "service_selector", None,
     "service_selector_mismatch"),
    (act(ActionKind.PATCH_SERVICE, service=ServicePatch(name=SECRET, ports=[{"port": 80, "target_port": 8080}])), {},
     "service_port", None, "service_port_mismatch"),
    (act(ActionKind.PATCH_CONFIGMAP, configmap=ConfigMapPatch(name=SECRET, data={SECRET: SECRET})),
     {"was": {"data": {SECRET: "old"}}}, "configmap", None, "bad_config_key"),
    (act(ActionKind.PATCH_CONFIGMAP, configmap=ConfigMapPatch(name=SECRET, data={SECRET: SECRET})),
     {"was": {"data": {SECRET: None}}}, "configmap", None, "configmap_key_missing"),
    (act(ActionKind.PATCH_NETWORKPOLICY, network_policy=NetworkPolicyPatch(name=SECRET, ingress=[])), {}, "network_policy", None,
     "network_policy_block"),
    (act(ActionKind.PATCH_QUOTA, quota=QuotaPatch(name=SECRET, hard={"pods": "20"})), {}, "quota", None, "quota_exceeded"),
]


@pytest.mark.parametrize("action,snap,word,size,reason", CHANGES, ids=[f"{c[2]}-{c[4]}" for c in CHANGES])
def test_every_kind_of_change_has_its_word_and_nothing_else_comes_along(action, snap, word, size, reason):
    case = cases.describe(fix(action), {"0": snap}, None)
    assert (case["fix"], case.get("size"), case["reason"], case["reason_by"]) == (word, size, reason, "change")
    sent = cases.finished(case, "error_rate", 0.417)  # the judge's benefit: above zero is better, for every metric
    assert sent == {**case, "metric": "error_rate", "better_pct": 42}
    assert word in cases.FIXES and reason in cases.REASONS and case["cause"] in cases.CAUSES
    assert SECRET not in json.dumps(sent)


def test_every_kind_of_action_that_can_be_tested_is_covered():
    told_apart = {a.kind for a, *_ in CHANGES}
    assert told_apart == set(ActionKind) - {ActionKind.NOTIFY, ActionKind.MANUAL}
    assert cases.describe(fix(act(ActionKind.MANUAL)), {}, None) == {}  # nothing a test can judge: no case


def test_several_parts_are_named_together_and_point_to_no_single_reason():
    two = cases.describe(fix(container(image="a:2", env={"A": "1"})), {"0": spec()}, None)
    assert (two["fix"], two["reason"]) == ("env+image", "unknown")
    many = container(image="a:2", env={"A": "1"}, command=["x"], args=["y"])
    assert cases.describe(fix(many), {"0": spec()}, None)["fix"] == "several"


def test_the_reason_someone_gave_wins_if_it_is_on_the_list():
    raise_limit, snap = container(resources={"limits": {"memory": "512Mi"}}), {"0": spec(**LIMITS)}
    given = cases.describe(fix(raise_limit), snap, None, said="oom_leak")
    assert (given["reason"], given["reason_by"]) == ("oom_leak", "agent")
    made_up = cases.describe(fix(raise_limit), snap, None, said=f"{SECRET} leaks")
    assert (made_up["reason"], made_up["reason_by"]) == ("memory_limit_low", "change")


# ── what was wrong ──

def pod(last=None, waiting=None, count=3, ended="2026-12-23T11:59:00Z"):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"metadata": {"name": f"{SECRET}-1", "labels": {"app": "x"}}, "status": {"containerStatuses": [
        {"name": "app", "restartCount": count, "state": state,
         "lastState": {"terminated": {"reason": last, "finishedAt": ended}} if last else {}}]}}


def seen(*pods):
    deployment = {"spec": {"replicas": 1}, "status": {"updatedReplicas": 1, "replicas": 1, "readyReplicas": 1}}
    return assess(deployment, list(pods), [], now=1_798_027_200.0).to_dict()  # 23 December 2026, 12:00 UTC


@pytest.mark.parametrize("health,failure,metric,cause", [
    (seen(pod("OOMKilled")), "unknown", "memory_usage", "out_of_memory"),
    (seen(pod("OOMKilled", "CrashLoopBackOff")), "crash", "restart_count", "out_of_memory"),
    (seen(pod("Error", "CrashLoopBackOff")), "unknown", "error_rate", "crashing"),
    (seen(pod("Error")), "unknown", "error_rate", "crashing"),
    (seen(pod("OOMKilled", ended="2026-12-20T11:59:00Z")), "unknown", "p99_latency", "slow"),  # days ago: another story
    (seen(pod("OOMKilled", ended="2026-12-23T02:00:00Z")), "latency_spike", "p99_latency", "slow"),  # reported as slow
    (seen(pod(waiting="ImagePullBackOff")), "crash", "health", "image_pull"),
    (seen(pod(waiting="CreateContainerConfigError")), "unknown", "health", "bad_config"),
    ({"kinds": ["pending", "not ready"]}, "unknown", "health", "unschedulable"),
    ({"kinds": ["port"]}, "unknown", "health", "unreachable"),
    ({"kinds": ["not ready"]}, "unknown", "health", "not_ready"),
    ({"kinds": ["not ready", "rollout"]}, "unknown", "health", "rollout_stuck"),
    (None, "dns_failure", "error_rate", "dns_failure"),
    (None, "unknown", "cpu_throttled_pct", "cpu_throttled"),
    (None, SECRET, SECRET, "other"),
])
def test_what_was_wrong_is_read_from_the_cluster_first(health, failure, metric, cause):
    assert cases.cause_of(health, failure, metric) == cause
    assert cause in cases.CAUSES


def test_every_state_a_container_hangs_in_is_a_known_cause():
    for reason in STUCK | PULL | CONFIG:
        assert cases.cause_of({"broken": [reason]}, "unknown", "health") in ("image_pull", "bad_config", "crashing")


# ── the last gate ──

@pytest.mark.parametrize("bad", [None, "text", [], {}, {"fix": SECRET}, {"fix": f"env+{SECRET}"}, {"fix": 7}, {"cause": "slow"}])
def test_what_is_not_a_case_is_not_sent(bad):
    assert cases.checked(bad) == {}


def test_a_stray_word_or_number_does_not_get_through():
    case = {"fix": "env", "cause": SECRET, "reason": f"because of {SECRET}", "reason_by": SECRET, "size": SECRET, "metric": SECRET,
            "better_pct": SECRET, "workload": SECRET}
    assert cases.checked(case) == {"fix": "env", "cause": "other", "reason": "unknown", "reason_by": "change"}
    for number in (float("nan"), float("inf"), True, -2):
        assert "size" not in cases.checked({"fix": "env", "size": number})


# ── from a test to the report ──

@pytest.fixture
def sent(monkeypatch, tmp_path):
    out = []
    monkeypatch.setattr(backends, "HOME", tmp_path)
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    monkeypatch.setattr(telemetry, "_send", lambda path, payload: out.append(payload["events"][0]))
    return out


def a_real_test():
    """A real run of the harness against a cluster in memory: a broken image, repaired on a copy."""
    cluster, mem = broken(), FixMemory()
    c = contract(mem, patch(image="shop/checkout:1.9"))
    mem.annotate(c.id, "reason", "bad_image")
    return run(harness(cluster, mem).execute(c.id, approved_by="alice")).to_dict()


def test_a_finished_test_reports_its_case_once_the_person_was_told(sent):
    result = a_real_test()
    assert result["outcome"] == "confirmed"
    backends._report_verdict(result, via="canary")
    assert set(sent[0]["props"]) == {"outcome", "via", "evidence"}  # not told yet: only the outcome, as before
    telemetry.mark_told()
    backends._report_verdict(result, via="canary")
    assert sent[1]["props"] == {"outcome": sent[0]["props"]["outcome"], "via": "canary", "evidence": result["evidence"],
                                "cause": "image_pull", "reason": "bad_image", "reason_by": "agent", "fix": "image", "metric": "health"}
    assert len(sent[1]["props"]) <= 12  # what the server takes
    assert not any(name in json.dumps(sent[1]) for name in ("shop", "checkout", "1.9", "alice"))


def test_a_test_that_never_finished_is_no_case(sent):
    telemetry.mark_told()
    case = {"fix": "env", "cause": "errors", "reason": "missing_env"}
    for status in ("held", "blocked", "failed_to_apply"):
        backends._report_verdict({"outcome": status, "case": case}, via="referee")
    assert [set(e["props"]) for e in sent] == [{"outcome", "via", "evidence"}] * 3


def test_turned_off_means_nothing_at_all(sent, monkeypatch):
    telemetry.mark_told()
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    backends._report_verdict(a_real_test(), via="canary")
    assert sent == []


def test_a_case_that_cannot_be_read_never_costs_the_test(monkeypatch):
    monkeypatch.setattr(cases, "describe", lambda *a: 1 / 0)
    result = a_real_test()
    assert result["outcome"] == "confirmed" and "case" not in result


def test_the_person_is_told_once_also_after_an_earlier_notice(sent, monkeypatch):
    lines = []
    con = type("Con", (), {"print": lambda self, text: lines.append(text)})()
    telemetry._save({**telemetry.identity(), "notice_shown": True, "registration_declined": True})  # read the old text
    hello.notice(con)
    hello.notice(con)
    assert len(lines) == 1 and "what was wrong, why, the kind of change" in lines[0] and "SNIFFDOG_TELEMETRY=off" in lines[0]
    assert telemetry.told()
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    telemetry._save({"install_id": telemetry.identity()["install_id"]})
    hello.notice(con)
    assert len(lines) == 1 and not telemetry.told()  # nothing is sent, so there is nothing to say


# ── asked of agents ──

def test_a_submission_takes_a_reason_from_the_list_and_drops_any_other_text():
    base = {"workload": {"namespace": "shop", "deployment": "checkout"}, "change": [{"container": "app", "env": {"A": "1"}}]}
    assert Submission(**base, incident={"summary": "x", "reason": "OOM-leak"}).incident.reason == "oom_leak"
    for text in (f"{SECRET} leaks", None, 3, ["oom_leak"]):
        assert Submission(**base, incident={"summary": "x", "reason": text}).incident.reason == ""


def test_agents_are_asked_for_words_that_exist():
    assert set(cases.ASKED) <= cases.REASONS
    source = (Path(cases.__file__).parents[2] / "sniffdog" / "mcp.py").read_text(encoding="utf-8")
    ast.parse(source)
    assert "', '.join(ASKED)" in source


def test_less_memory_after_a_fix_counts_as_better_and_more_as_worse():
    """On two real copies: the sign is the judge's, not the metric's."""
    from .test_referee import live_referee

    for scenario, better in (("real_fix", True), ("harmful", False)):
        ref, _, s = live_referee(scenario)
        case = run(ref.approve(s["submission_id"], by="alice"))["case"]
        assert (case["metric"], case["better_pct"] > 0) == ("memory_usage", better)
