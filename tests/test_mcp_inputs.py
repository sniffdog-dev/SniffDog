"""What agents type into Sniffdog's tools, and what they hear when it does not fit (sniffdog/mcp_inputs.py). Asked of the real
server as a process of its own, against a pretend cluster."""

import json
import subprocess
import time

import pytest

from sniffdog import mcp_inputs as I

from .living import Living
from .mcp_client import McpClient
from .pretend import command

W = {"namespace": "shop", "deployment": "payments"}
ARGV = [*command(), "mcp", "--agent", "claude"]  # as the installed command starts it: python -m does not start the compiled release


@pytest.fixture(scope="module")
def cluster():
    with Living() as c:
        c.shop()
        c.stateful("shop", "db")
        yield c


@pytest.fixture(scope="module")
def client(cluster):
    with McpClient(ARGV, cluster.env(USERNAME="dev", USER="dev"), cwd=str(cluster.home), answer=lambda q: {"action": "decline"}) as c:
        yield c


@pytest.mark.parametrize("tool,inputs,said", [
    ("check_workload", {}, "it needs namespace and deployment. It takes: namespace (needed), deployment (needed)."),
    ("check_workload", {"namespace": "shop", "deployment": "paymets"}, "There is no Deployment 'paymets' in shop. It has: payments, web, statefulset/db."),
    ("check_workload", {"namespace": "shop", "deployment": "sts/dv"}, "There is no StatefulSet 'dv' in shop. It has: payments, web, statefulset/db."),
    ("check_workload", {"namespace": "shp", "deployment": "web"}, "There is no namespace 'shp' in this cluster. It has: shop"),
    ("check_workload", {"namespace": "shop", "deployment": "x" * 100_000}, "is no Kubernetes name"),
    ("check_workload", {"namespace": "", "deployment": "web"}, "The namespace is missing"),
    ("what_died", {"namespace": "shp"}, "There is no namespace 'shp'"),  # not "nothing died"
    ("what_died", {"hours": "a day"}, "hours: Input should be a valid number"),
    ("check_cluster", {"namespace": "shp"}, "There is no namespace 'shp'"),
    ("was_it_me", {"namespace": "shop", "deployment": "nope"}, "There is no Deployment 'nope' in shop"),
    ("backtest", {**W, "memory_limit": "512"}, "512 bytes: write it like 512Mi"),
    ("practice", {"action": "remove"}, '"start" (creates the practice incident) or "stop"'),  # anything unknown used to start one
    ("fire_drill", {"action": "look"}, "needs the drill_id"),
    ("remember", {"note": "x" * 100_000}, "at most 500 letters, and this has 100000"),  # this one took minutes
    ("get_verdict", {"submission_id": "sub_000000000000"}, "history without inputs lists the open and the latest fixes"),
    ("ask_person", {"submission_id": "y" * 100_000}, "There is no submission yyyy"),
    ("submit_fix", {"workload": {"namespace": "shop", "deployment": "nope"}, "change": [{"container": "app", "image": "x:2"}]},
     "There is no Deployment 'nope' in shop"),
    ("submit_fix", {"workload": {"namespace": "shop", "kind": "DaemonSet", "name": "agent"}, "change": [{"container": "app", "image": "x:2"}]},
     "There is no DaemonSet 'agent' in shop"),
    ("submit_fix", {"workload": W, "replicas": 3}, "submit_fix has no input `replicas`, so that was not used"),
    ("submit_fix", {"workload": W, "change": [{"container": "app", "image": "x:2"}], "claim": "faster"}, 'claim: Input should be a valid dictionary (What the '),
])
def test_what_does_not_fit_is_said_in_a_sentence_to_act_on(client, tool, inputs, said):
    a = client.call(tool, **inputs)
    assert a.error and said in a.text, a.text
    assert len(a.text) <= I.LONGEST + 400 and "pydantic" not in a.text and "Error executing" not in a.text
    assert a.took < 10


@pytest.mark.parametrize("name", ["web", "deploy/web", "deployment/web", "deployment.apps/web", "shop/web", " web "])
def test_a_workload_can_be_named_the_way_kubectl_names_it(client, name):
    assert client.call("check_workload", namespace="shop", deployment=name).data["workload"] == "shop/web"
    assert client.call("check_workload", namespace="shop", deployment="shop/web").data["workload"] == "shop/web"


@pytest.mark.parametrize("tool,inputs", [
    ("backtest", {"namespace": "shop", "deployment": "statefulset/db", "memory_limit": "1Gi"}),
    ("backtest", {"namespace": "shop", "deployment": "db", "memory_limit": "1Gi"}), ("was_it_me", {"namespace": "shop", "deployment": "sts/db"})])
def test_a_tool_that_reads_only_deployments_says_so(client, tool, inputs):
    a = client.call(tool, **inputs)
    assert a.error and "db in shop is a StatefulSet, and this tool reads only Deployments. check_workload looks at it" in a.text, a.text


def test_another_kind_is_looked_at_and_its_fix_taken(client):
    names = ["db", "sts/db", "statefulset/db"]
    for name in names:
        seen = client.call("check_workload", namespace="shop", deployment=name)
        assert not seen.error and seen.data["workload"] == "shop/statefulset/db" and seen.data["replicas"] == {"wanted": 3, "ready": 3}, seen.text
    first, *others = [client.call("submit_fix", workload={"namespace": "shop", "deployment": name}, change=[{"container": "app", "image": "postgres:17"}])
                      for name in names]
    assert not first.error and first.data["deployment"] == "statefulset/db" and first.data["verification"] == "part", first.text
    for again in others:  # the same workload, however it is written
        assert again.error and f"already waits for the person, {first.data['submission_id']}" in again.text, again.text


def test_history_without_inputs_lists_what_goes_back_by_itself(client, cluster):
    folder = cluster.sniffdog_home / "changes"
    folder.mkdir(parents=True, exist_ok=True)
    change = {"id": "ch_abc123", "namespace": "shop", "status": "armed", "deadline": time.time() + 540, "changes": [{"name": "web"}],
              "command": "kubectl -n shop scale deploy/web --replicas=3"}
    (folder / "ch_abc123.json").write_text(json.dumps(change), encoding="utf-8")
    try:
        (timer,) = client.call("history").data["undo_timers"]
    finally:
        (folder / "ch_abc123.json").unlink()
    assert timer["workload"] == "shop/web" and timer["goes_back_in_minutes"] == 9 and "sniffdog try undo ch_abc123" in timer["next"]


def test_an_input_the_tool_does_not_have_is_said_beside_the_answer(client):
    a = client.call("what_died", since="1h")
    assert not a.error and '"casualties"' in a.text and "what_died has no input `since`, so that was not used" in a.text


def test_a_fix_can_be_written_the_way_kubernetes_writes_it(client):
    for where, change, settings in (
            ("shop/web", {"container": "app", "env": {"CACHE_MB": 80, "FAST": True}}, ("CACHE_MB=80", "FAST=true")),
            ("shop/payments", [{"container": "app", "env": [{"name": "CACHE_MB", "value": "80"}]}], ("CACHE_MB=80",))):
        a = client.call("submit_fix", workload=where, change=change, incident="it is slow")
        assert not a.error, a.text
        opened = next(f for f in client.call("history").data["open"] if f["id"] == a.data["submission_id"])
        assert opened["workload"] == where and all(s in opened["change"] for s in settings), opened


def test_a_second_fix_hears_which_one_is_open_and_how_to_go_on(client):
    second = client.call("submit_fix", workload="shop/web", change={"container": "app", "image": "web:2"})
    first = next(f["id"] for f in client.call("history").data["open"] if f["workload"] == "shop/web")
    assert second.error and first in second.text and "CACHE_MB=80" in second.text and "ask_person" in second.text
    assert f'`sniffdog referee reject {first} --reason "replaced"`' in second.text


def test_withdrawing_the_first_makes_room_for_the_second(client, cluster):
    open_now = {f["workload"]: f["id"] for f in client.call("history").data["open"]}
    ran = cluster.sniffdog("referee", "reject", open_now["shop/web"], "--reason", "replaced", USERNAME="dev", USER="dev")
    assert ran.code == 0, ran.text
    a = client.call("submit_fix", workload="shop/web", change={"container": "app", "env": {"CACHE_MB": "90"}})
    assert not a.error, a.text


def test_records_that_are_damaged_are_a_sentence_and_the_failure_goes_to_the_log(cluster):
    """No name for the person at this machine used to end every submission with "Error executing tool" and nothing else."""
    env = cluster.env(USERNAME=None, USER=None, LOGNAME=None, LNAME=None, SNIFFDOG_USER=None, SNIFFDOG_HOME=str(cluster.folder / "broken"))
    (cluster.folder / "broken").mkdir(exist_ok=True)
    (cluster.folder / "broken" / "memory.sqlite3").write_text("this is no database" * 100)
    with McpClient(ARGV, env, cwd=str(cluster.home)) as c:
        a = c.call("submit_fix", workload=W, change=[{"container": "app", "env": {"CACHE_MB": "80"}}])
        assert a.error and "is damaged" in a.text and "nothing in your inputs" in a.text and "Error executing" not in a.text, a.text
        assert not c.call("what_died").error  # and the server goes on
    assert "Traceback" in "".join(c.log)


def test_a_failure_nobody_foresaw_says_how_to_go_on():
    said = I.crash(RuntimeError("password='hunter2' of a thing nobody thought of"))
    assert "Sniffdog itself failed here (RuntimeError" in said and "sniffdog doctor" in said and "hunter2" not in said


def test_answers_are_short_and_readable(client):
    seen = client.call("what_died").data["casualties"][0]
    assert seen["ref"] == "shop/payments" and seen["first"].startswith("20") and "T" in seen["first"]
    assert all(v is not None and v != "" for v in seen.values())
    assert "submit_fix" in seen["next_step"] and "the person can run" in seen["next_step"]  # an agent may not start a tune itself


@pytest.mark.parametrize("value", [{}, [], "text", {"a": 1}, {"a": [], "b": {}, "ä": "日本\n\"x\""}, {"a": [{"b": [1, 2]}, {"c": None}], "d": [1, 2]}])
def test_the_layout_changes_nothing(value):
    text = I.laid_out(value)
    assert json.loads(text) == value and "\\u" not in text


@pytest.mark.parametrize("tool,inputs", [
    ("dead_pod", {"namespace": "shop", "deployment": "payments"}), ("check_workload", {"namespace": "shop", "workload": "payments"}),
    ("check_workload", {"ns": "shop", "name": "deploy/payments"}), ("history", {"namespace": "shop", "workload": "payments"})])
def test_an_input_by_the_name_another_tool_has_for_it(client, tool, inputs):
    a = client.call(tool, **inputs)
    assert not a.error and "payments" in a.text and "has no input" not in a.text, a.text


def test_a_fix_can_be_named_by_any_of_its_ids(client):
    fix = client.call("history").data["open"][0]["id"]
    for name in ("submission_id", "id", "fix_id"):
        assert client.call("get_verdict", **{name: fix}).data["submission_id"] == fix


def test_the_list_of_tools_has_no_ballast(client):
    """Clients that load it all put it before every conversation."""
    tools = client.request("tools/list", {})["tools"]
    text = json.dumps(tools, ensure_ascii=False)
    assert len(tools) >= 24 and "  " not in text and len(text) < 26_500
    assert not any("title" in p for t in tools for p in t["inputSchema"]["properties"].values())
    submit = next(t for t in tools if t["name"] == "submit_fix")
    assert submit["inputSchema"]["required"] == ["workload"] and "\nchange: [{" in submit["description"]


def test_only_a_deployment_loses_its_kind():
    fix = {"workload": {"namespace": "shop", "kind": "StatefulSet", "name": "db"}}
    assert I.tidy("submit_fix", fix) == fix and I.target(fix["workload"]) == ("shop", "statefulset/db")
    for kind in ("Deployment", "deploy", "deployments.apps"):
        assert I.tidy("submit_fix", {"workload": {"namespace": "shop", "kind": kind, "name": "web"}})["workload"] == {"namespace": "shop", "deployment": "web"}
    assert I.tidy("check_workload", {"namespace": "shop", "deployment": "ds/agent"})["deployment"] == "daemonset/agent"


def test_numbers_and_times():
    assert I.brief({"a": None, "b": "", "c": [], "d": False, "e": 56.666666, "f": 1234567.8}) == {"c": [], "d": False, "e": 56.67, "f": 1234568}
    assert I.brief({"when": 1798046330.0})["when"].startswith("2026-12-2") and I.brief({"bytes": 1798046330.0}) == {"bytes": 1798046330}


def test_started_by_hand_the_server_says_what_it_is(cluster):
    """An agent, or a person, that runs `sniffdog mcp` to see whether it works used to see nothing at all."""
    env = cluster.env(USERNAME="dev", USER="dev")
    ran = subprocess.run(ARGV, stdin=subprocess.DEVNULL, capture_output=True, env=env, cwd=str(cluster.home), timeout=60)
    said = ran.stderr.decode()
    assert ran.returncode == 0 and ran.stdout == b""  # stdout belongs to a client
    assert "sniffdog referee connect <claude, cursor, vscode, windsurf, codex or gemini>" in said and "sniffdog doctor" in said


def test_and_so_it_does_to_a_shell_that_waits(cluster):
    """Many shells of agents leave stdin open and give up after a minute or two: what stands there by then is what the agent reads."""
    process = subprocess.Popen(ARGV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               env=cluster.env(USERNAME="dev", USER="dev"), cwd=str(cluster.home))
    try:
        assert b"server for coding agents" in process.stderr.readline()
        assert process.poll() is None  # and it still serves whoever comes late
        hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "late", "version": "1"}}}
        process.stdin.write(json.dumps(hello).encode() + b"\n")
        process.stdin.flush()
        assert json.loads(process.stdout.readline())["result"]["serverInfo"]["name"] == "sniffdog"
    finally:
        process.kill()
        process.communicate()


def test_a_client_never_hears_it(client):
    client.call("history")
    assert "server for coding agents" not in "".join(client.log)


def test_no_cluster_is_said_by_every_tool_that_needs_one(cluster):
    env = cluster.env(USERNAME="dev", USER="dev", KUBECONFIG=str(cluster.folder / "none"),
                      SNIFFDOG_HOME=str(cluster.folder / "without a cluster"))
    with McpClient(ARGV, env, cwd=str(cluster.home)) as c:
        for tool, inputs in (("what_died", {}), ("check_cluster", {}), ("check_workload", W), ("backtest", {**W, "memory_limit": "1Gi"}),
                             ("submit_fix", {"workload": W, "change": [{"container": "app", "image": "x:2"}]})):
            a = c.call(tool, **inputs)
            assert a.error and "kubeconfig" in a.text.lower() and len(a.text) < 600, (tool, a.text)
        assert not c.call("history").error and not c.call("scorecard").error  # what is on this machine needs no cluster


@pytest.mark.parametrize("given, takes, meant", [
    ({"kind": "StatefulSet", "deployment": "db"}, "deployment", "statefulset/db"), ({"kind": "Deployment", "deployment": "web"}, "deployment", "web"),
    ({"kind": "daemonsets", "workload": "agent"}, "workload", "daemonset/agent"),
    ({"kind": "StatefulSet", "deployment": "statefulset/db"}, "deployment", "statefulset/db")])
def test_a_kind_next_to_the_name_is_understood(given, takes, meant):
    from sniffdog import mcp_inputs

    out = mcp_inputs.tidy("check_workload", {"namespace": "shop", **given}, {"properties": {"namespace": {}, takes: {}}})
    assert out == {"namespace": "shop", takes: meant}
