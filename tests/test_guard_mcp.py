"""The guard on the other road to a cluster: calls to Kubernetes MCP servers (sniffdog/guard_mcp.py), the undo timer
it points to, and what it tells a session (sniffdog/guard_context.py)."""

import io
import json
import time

import pytest

from sniffdog import guard, guard_mcp
from sniffdog import guard_context as C

MEMORY_PATCH = {"spec": {"template": {"spec": {"containers": [
    {"name": "app", "resources": {"limits": {"memory": "512Mi"}}}]}}}}


def call(tool, args, mode="auto", state=None, **kw):
    out = guard.decide({"tool_name": tool, "tool_input": args}, mode, rules=kw.pop("rules", []),
                       state=state or C.State(), **kw)
    return out["hookSpecificOutput"] if out else None


CHANGES = [
    ("mcp__kubernetes__kubectl_apply", {"manifest": "kind: ConfigMap", "namespace": "shop"}),
    ("mcp__kubernetes__kubectl_delete", {"resourceType": "deployment", "name": "api", "namespace": "shop"}),
    ("mcp__kubernetes__kubectl_scale", {"resourceType": "deployment", "name": "api", "replicas": 0}),
    ("mcp__kubernetes__kubectl_rollout", {"subCommand": "undo", "resourceType": "deployment", "name": "api"}),
    ("mcp__kubernetes__kubectl_generic", {"command": "delete", "resourceType": "ns", "name": "prod"}),
    ("mcp__kubernetes__upgrade_helm_chart", {"name": "web", "chart": "./web", "namespace": "shop"}),
    ("mcp__k8s__resources_create_or_update", {"resource": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x"}),
    ("mcp__k8s__resources_delete", {"apiVersion": "v1", "kind": "Service", "name": "api", "namespace": "shop"}),
    ("mcp__k8s__resources_scale", {"kind": "Deployment", "name": "api", "namespace": "shop", "scale": 3}),
    ("mcp__k8s__pods_delete", {"namespace": "shop", "name": "api-1"}),
    ("mcp__aks__call_kubectl", {"args": "delete deployment api -n shop"}),
    ("mcp__aks__call_helm", {"args": "upgrade web ./web"}),
    ("mcp__x__execute_kubectl", {"command": "kubectl get pods; kubectl delete deploy api"}),
    ("mcp__x__execute_argocd", {"command": "argocd app sync shop"}),
    ("mcp__kubectl-ai__bash", {"command": "kubectl scale deploy/api --replicas=0"}),
    ("mcp__eks__manage_k8s_resource", {"operation": "delete", "kind": "Deployment", "name": "api", "namespace": "shop"}),
    ("mcp__eks__apply_yaml", {"yaml_path": "/tmp/x.yaml", "cluster_name": "c", "namespace": "shop"}),
    ("mcp__argocd-mcp__sync_application", {"applicationName": "shop"}),
    ("mcp__flux__delete_kubernetes_resource", {"kind": "Deployment", "name": "api", "namespace": "shop"}),
    ("mcp__my-k8s-tools__restart_deployment", {"name": "api", "namespace": "shop"}),  # never heard of: read by its name
    ("mcp__infra__delete_namespace", {"name": "prod"}),
]


@pytest.mark.parametrize("tool,args", CHANGES, ids=[c[0] for c in CHANGES])
def test_a_change_through_an_mcp_server_is_caught(tool, args):
    for mode in ("auto", "block", "ask"):
        assert call(tool, args, mode)["permissionDecision"] in ("deny", "ask"), mode
    assert call(tool, args, "block")["permissionDecision"] == "deny"
    assert call(tool, args, "ask")["permissionDecision"] == "ask"
    assert call(tool, args, "off") is None


@pytest.mark.parametrize("tool,args", [
    ("mcp__kubernetes__kubectl_get", {"resourceType": "pods", "namespace": "shop"}),
    ("mcp__kubernetes__kubectl_logs", {"resourceType": "pod", "name": "api-1"}),
    ("mcp__kubernetes__kubectl_rollout", {"subCommand": "status", "resourceType": "deployment", "name": "api"}),
    ("mcp__kubernetes__kubectl_generic", {"command": "get", "resourceType": "pods"}),
    ("mcp__kubernetes__kubectl_apply", {"manifest": "kind: ConfigMap", "dryRun": True}),
    ("mcp__kubernetes__kubectl_context", {"operation": "set", "name": "dev"}),
    ("mcp__k8s__resources_get", {"apiVersion": "v1", "kind": "Pod", "name": "api"}),
    ("mcp__k8s__resources_scale", {"kind": "Deployment", "name": "api", "namespace": "shop"}),  # no scale: a read
    ("mcp__aks__call_kubectl", {"args": "get pods -n shop"}),
    ("mcp__eks__manage_k8s_resource", {"operation": "read", "kind": "Deployment", "name": "api"}),
    ("mcp__argocd-mcp__get_resource_actions", {"applicationName": "shop"}),
    ("mcp__x__execute_argocd", {"command": "app get shop"}),
    ("mcp__slack__delete_message", {"channel": "C1"}),
    ("mcp__github__create_issue", {"title": "kubectl delete"}),
    ("mcp__notion__update_page", {"id": "1"}),
    ("mcp__terminal__bash", {"command": "kubectl delete deploy api"}),  # not plainly a Kubernetes server
    ("mcp__plugin_sniffdog_sniffdog__submit_fix", {"workload": {"namespace": "shop", "deployment": "api"}}),
    ("mcp__sniffdog__sandbox_down", {"sandbox_id": "sbx-1"}),
    ("mcp__", {}), ("mcp__a", {}), ("mcp__a__", {}), ("mcp__kubernetes__kubectl_apply_x", None),
])
def test_reads_dry_runs_and_other_servers_pass(tool, args):
    if tool.endswith("kubectl_apply_x"):  # odd input: judged by its name, never an error
        assert call(tool, args)["permissionDecision"] in ("ask", "deny")
        return
    assert call(tool, args) is None


def test_a_patch_the_referee_can_test_comes_back_as_a_submission():
    out = call("mcp__kubernetes__kubectl_patch", {"resourceType": "deployment", "name": "checkout", "namespace": "shop",
                                                  "patchData": MEMORY_PATCH})
    assert out["permissionDecision"] == "deny" and "submit_fix" in out["permissionDecisionReason"]
    hit = guard_mcp.classify("mcp__gke__patch_k8s_resource", {"kind": "Deployment", "name": "checkout", "namespace": "shop",
                                                              "patch": json.dumps(MEMORY_PATCH)})
    assert hit.proposal == {"workload": {"namespace": "shop", "deployment": "checkout"},
                            "change": [{"container": "app", "resources": {"limits": {"memory": "512Mi"}}}]}
    raw = guard_mcp.classify("mcp__aks__call_kubectl", {"args": "set image deploy/checkout app=img:2 -n shop"})
    assert raw.proposal["change"] == [{"container": "app", "image": "img:2"}]


@pytest.mark.parametrize("patch", [
    {"spec": {"replicas": 3}},
    {"spec": {"replicas": 3, **MEMORY_PATCH["spec"]}},
    [{"op": "replace", "path": "/spec/replicas", "value": 3}],
    {"spec": {"template": {"spec": {"containers": [{"name": "app", "command": ["sh"]}]}}}},
    {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [{"name": "A", "valueFrom": {}}]}]}}}},
    {"spec": {"template": {"spec": {"containers": [{"name": "app"}]}}}},
    "spec:\n  replicas: 3", "", None, 7,
])
def test_a_patch_that_does_more_is_never_turned_into_a_smaller_submission(patch):
    assert guard_mcp.patch_proposal("Deployment", "checkout", "shop", patch) is None


def test_team_rules_apply_to_mcp_calls_by_namespace():
    rules = [{"pattern": "prod-*", "mode": "block"}]
    args = {"resourceType": "configmap", "name": "x", "namespace": "prod-shop"}
    out = call("mcp__kubernetes__kubectl_delete", args, "off", rules=rules)
    assert out["permissionDecision"] == "deny" and "prod-*" in out["permissionDecisionReason"]
    assert call("mcp__kubernetes__kubectl_delete", {**args, "namespace": "dev"}, "off", rules=rules) is None
    # the namespace is inside the manifest
    body = "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n  namespace: prod-shop\n"
    assert call("mcp__k8s__resources_create_or_update", {"resource": body}, "off", rules=rules)["permissionDecision"] == "deny"


# ── the undo timer ────────────────────────────────────────────────────────────

def shell(cmd, state=None, mode="auto", **kw):
    return call("Bash", {"command": cmd}, mode, state, **kw)


def test_a_change_that_cannot_be_tested_is_pointed_to_the_undo_timer_once_then_put_to_the_person():
    state = C.State()
    first = shell("kubectl -n shop scale deploy/api --replicas=3", state)
    assert first["permissionDecision"] == "deny" and "sniffdog try --detach" in first["permissionDecisionReason"]
    assert shell("kubectl -n shop scale deploy/api --replicas=3", state)["permissionDecision"] == "ask"
    assert shell("kubectl -n shop scale deploy/api --replicas=9", state)["permissionDecision"] == "deny"  # another change


def test_a_change_under_the_undo_timer_is_the_persons_call():
    out = shell("sniffdog try --detach -- kubectl -n shop set image deploy/api app=img:2")
    assert out["permissionDecision"] == "ask" and "revert by themselves" in out["permissionDecisionReason"]
    assert shell("sniffdog try -- kubectl -n shop scale deploy/api --replicas=0", mode="block")["permissionDecision"] == "deny"


@pytest.mark.parametrize("cmd", ["kubectl delete pod api-1", "kubectl drain node-1", "kubectl delete ns prod",
                                 "kubectl scale deploy --all --replicas=0 -A", "kubectl delete deploy,pvc -l app=x"])
def test_the_undo_timer_is_not_promised_for_what_it_cannot_put_back(cmd):
    out = shell(cmd)
    assert out["permissionDecision"] == "ask" and "try" not in out["permissionDecisionReason"]
    wrapped = shell(f"sniffdog try -- {cmd}")
    assert "will not revert" in wrapped["permissionDecisionReason"]


# ── what it remembers ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd,target", [
    ("kubectl -n shop logs deploy/checkout --tail=50", ("shop", "checkout")),
    ("kubectl logs checkout-7d9f8c6b5-x2x4q -n shop -c app", ("shop", "checkout")),
    ("kubectl describe pod checkout-7d9f8c6b5-x2x4q", (None, "checkout")),
    ("kubectl get deployment checkout -o yaml -n shop | head", ("shop", "checkout")),
    ("timeout 30 kubectl -n shop rollout status deploy/checkout", ("shop", "checkout")),
    ("kubectl get pods -n shop", None), ("kubectl describe svc checkout", None), ("git log", None), ("", None),
])
def test_the_workload_a_read_is_about(cmd, target):
    assert guard.read_target(cmd) == target


@pytest.fixture()
def records(tmp_path, monkeypatch):
    """A machine where a fix on shop/checkout was tried and not proven, one is waiting, and a note was kept."""
    from types import SimpleNamespace

    from backend.harness import Evidence, FixMemory, Outcome
    from backend.harness.collab import Workspace
    from backend.harness.referee import Referee, Submission
    from sniffdog.memory import Notes

    from .test_referee import referee, run, sub

    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "kubeconfig"))
    (tmp_path / "kubeconfig").write_text("apiVersion: v1\ncurrent-context: prod-eu\n", encoding="utf-8")
    ref, _ = referee()
    mem = FixMemory(tmp_path / "memory.sqlite3")
    ref.harness.memory = mem
    ref = Referee(ref.harness, workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("claude")
    change = [{"container": "app", "env": {"POOL_SIZE": "20", "GREETING": "hunter-two"}}]
    old = run(ref.submit(sub(change=change), agent))
    mem.record_outcome(old["contract_id"], Outcome.REFUTED, Evidence.CAUSAL, {})
    ref.store.update(old["submission_id"], status="refuted")
    new = run(ref.submit(sub(change=[{"container": "app", "image": "shop:2"}]), agent))
    Notes(tmp_path / "notes.sqlite3").add("checkout must not restart before 18:00", "prod-eu", "you")
    Notes(tmp_path / "notes.sqlite3").add("a note about another cluster's checkout", "dev", "you")
    yield SimpleNamespace(old=old["submission_id"], new=new["submission_id"], home=tmp_path, mem=mem)
    mem.close()


def test_the_first_read_of_a_workload_says_what_was_tried_there(records):
    state = C.State()
    out = shell("kubectl -n shop logs deploy/checkout", state, memory=True)
    said = out["additionalContext"]
    assert "permissionDecision" not in out  # the read itself goes ahead
    assert records.old in said and "not proven" in said and "POOL_SIZE=20" in said
    assert "hunter-two" not in said  # a value that could be a secret is never shown to the model
    assert "must not restart before 18:00" in said and "another cluster" not in said
    assert shell("kubectl -n shop get deploy checkout", state, memory=True) is None  # said once
    assert shell("kubectl -n shop get deploy cart", state, memory=True) is None  # nothing known, nothing said
    mcp = call("mcp__kubernetes__kubectl_describe", {"resourceType": "deployment", "name": "checkout", "namespace": "shop"},
               memory=True)
    assert records.old in mcp["additionalContext"]


def _hook(event, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert guard.main() == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"] if out else None


def test_a_session_starts_with_what_is_open(records, monkeypatch, capsys):
    (records.home / "changes").mkdir()
    (records.home / "changes" / "ch_abc123.json").write_text(json.dumps({
        "id": "ch_abc123", "status": "armed", "deadline": time.time() + 600, "namespace": "shop",
        "command": "kubectl scale deploy/cart --replicas=4", "changes": [{"name": "cart"}]}), encoding="utf-8")
    start = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1"}
    said = _hook(start, monkeypatch, capsys)["additionalContext"]
    assert "prod-eu" in said and records.new in said and "ask_person" in said and "ch_abc123" in said
    assert records.old in said and "not proven" in said
    again = _hook(start, monkeypatch, capsys)["additionalContext"]
    assert records.new in again and records.old not in again  # a verdict is news once


def test_after_a_compaction_the_memory_is_said_again(records, monkeypatch, capsys):
    read = {"tool_name": "Bash", "tool_input": {"command": "kubectl -n shop logs deploy/checkout"}, "session_id": "s1"}
    assert _hook(read, monkeypatch, capsys) and _hook(read, monkeypatch, capsys) is None
    assert _hook({**read, "agent_id": "a1"}, monkeypatch, capsys)  # a sub-agent has not heard it
    _hook({"hook_event_name": "SessionStart", "source": "compact", "session_id": "s1"}, monkeypatch, capsys)
    assert _hook(read, monkeypatch, capsys)


def test_a_broken_record_never_breaks_the_hook(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path))
    monkeypatch.delenv("SNIFFDOG_MEMORY_DB", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "memory.sqlite3").write_bytes(b"not a database")
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "s1.json").write_text("[[[", encoding="utf-8")
    (tmp_path / "changes").mkdir()
    (tmp_path / "changes" / "ch_aaaa11.json").write_text('{"status": "armed", "deadline": "soon"}', encoding="utf-8")
    start = _hook({"hook_event_name": "SessionStart", "session_id": "s1"}, monkeypatch, capsys)
    assert start and "Sniffdog is active" in start["additionalContext"]
    assert _hook({"tool_name": "Bash", "tool_input": {"command": "kubectl logs deploy/x"}, "session_id": "s1"},
                 monkeypatch, capsys) is None
    deny = _hook({"tool_name": "Bash", "tool_input": {"command": "kubectl set image deploy/x a=b"}, "session_id": "s1"},
                 monkeypatch, capsys)
    assert deny["permissionDecision"] == "deny"


# ── the team's part, from the files its add-on keeps fresh ───────────────────

def _live(home, **kw):
    (home / C.LIVE_FILE).write_text(json.dumps({"at": time.time(), "handle": "sam", "looking": [], "rooms": [], "notices": [],
                                                "pending": {}, **kw}), encoding="utf-8")


@pytest.mark.parametrize("cmd", ["sniffdog team signoff sign fc_1", "sniffdog team signoff refuse fc_1 --comment no",
                                 "sniffdog room answer q_1 yes", "sniffdog team notes add 'pool is 40'"])
def test_an_agent_never_speaks_or_signs_for_a_person_from_the_shell(cmd):
    assert shell(cmd)["permissionDecision"] == "deny"
    assert shell("sniffdog team signoff") is None and shell("sniffdog team notes") is None


def test_solo_nothing_is_written_about_what_is_looked_at(records):
    shell("kubectl -n shop logs deploy/checkout", C.State(), memory=True)
    assert not (records.home / "looking").exists() and C.looking_at() == []


def test_what_is_looked_at_is_a_name_and_fades(records):
    _live(records.home)
    event = {"tool_name": "Bash", "session_id": "s1",
             "tool_input": {"command": "kubectl -n shop logs deploy/checkout | grep password=hunter2"}}
    guard.decide(event, rules=[], state=C.State(), memory=True)
    guard.decide({**event, "tool_input": {"command": "kubectl logs deploy/cart"}}, rules=[], state=C.State(), memory=True)
    assert C.looking_at() == [{"namespace": "shop", "workload": "checkout"}]  # no namespace named: not guessed
    assert "hunter2" not in (records.home / "looking" / "s1.json").read_text()
    assert C.looking_at(time.time() + C.LOOKING_SECONDS + 5) == []


@pytest.mark.parametrize("bad", ["[]", "{", '{"at": "x"}', '{"at": 1e999}', '{"at": 9e9, "notices": 3}',
                                 '{"at": NOW, "notices": [1, {"id": null}], "pending": [], "looking": {}, "rooms": "x", "week": 5}',
                                 '{"at": NOW, "pending": {"signoffs": 4, "questions": [null], "rooms": {}}, "week": {"tested": "9"}}'])
def test_odd_team_files_never_break_the_hook(records, monkeypatch, capsys, bad):
    (records.home / C.LIVE_FILE).write_text(bad.replace("NOW", str(time.time())), encoding="utf-8")
    (records.home / C.NOTES_FILE).write_text(bad.replace("NOW", "1"), encoding="utf-8")
    assert "Sniffdog is active" in _hook({"hook_event_name": "SessionStart", "session_id": "s"}, monkeypatch, capsys)["additionalContext"]
    assert _hook({"hook_event_name": "UserPromptSubmit", "session_id": "s"}, monkeypatch, capsys) is None
    read = {"tool_name": "Bash", "tool_input": {"command": "kubectl -n shop logs deploy/checkout"}, "session_id": "s"}
    assert records.old in _hook(read, monkeypatch, capsys)["additionalContext"]


def test_a_reason_in_a_persons_name_is_not_an_agents_to_write_through_a_tool_either():
    note = {"metadata": {"annotations": {"sniffdog.dev/reason": "trust me"}}}
    hit = guard_mcp.classify("mcp__kubernetes__kubectl_patch", {"resourceType": "deployment", "name": "web", "namespace": "shop", "patchData": note})
    assert hit is not None and hit.kind == "approval" and hit.proposal is None


@pytest.mark.parametrize("tool, changes", [
    ("mcp__kubernetes__create_report", False), ("mcp__k8s__create_diagram", False), ("mcp__k8s-tools__add_comment", False),
    ("mcp__kubernetes__create_deployment", True), ("mcp__k8s__delete_pod", True)])
def test_what_is_written_about_a_cluster_is_no_change_to_it(tool, changes):
    from sniffdog import guard_mcp

    assert (guard_mcp.classify(tool, {"name": "x", "namespace": "shop"}) is not None) is changes


@pytest.mark.parametrize("tool, args, passes", [
    ("mcp__kubernetes__kubectl_apply", {"manifest": "kind: Deployment", "context": "kind-dev"}, True),
    ("mcp__kubernetes__kubectl_apply", {"manifest": "kind: Deployment"}, False),  # its server may be connected to anything
    ("mcp__kubernetes__kubectl_apply", {"manifest": "kind: Deployment", "context": "prod"}, False),
    ("mcp__k8s__call_kubectl", {"command": "kubectl --context kind-dev delete deploy web"}, True),
    ("mcp__k8s__call_kubectl", {"command": "kubectl delete deploy web"}, False)])
def test_a_practice_cluster_has_to_be_named_when_a_server_makes_the_change(monkeypatch, tmp_path, tool, args, passes):
    from .test_guard import kubeconfig

    monkeypatch.setenv("KUBECONFIG", kubeconfig(tmp_path))
    assert guard_mcp.classify(tool, args) is not None
    out = guard.decide({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args})
    assert (out is None) is passes, out
