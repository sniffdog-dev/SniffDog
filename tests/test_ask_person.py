"""The agent's side of a fix over MCP: the person decides in a dialog, the test runs on its own, the verdict is waited
for and proven results become Markdown (sniffdog/mcp.py, sniffdog/ask_person.py, sniffdog/look.py)."""

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest
from mcp_types import ElicitResult, Implementation

from mcp.client.client import Client
from sniffdog import ask_person as A
from sniffdog import backends as b
from sniffdog import mcp as M

from .test_referee_cli import workspace  # noqa: F401

FIX = {"workload": {"namespace": "shop", "deployment": "checkout"},
       "change": [{"container": "app", "env": {"POOL": "20"}, "resources": {"limits": {"memory": "512Mi"}}}],
       "claim": {"metric": "error_rate", "direction": "down", "min_effect_pct": 15}}
MODES = ["legacy", "auto"]  # the dialog travels differently before and after the 2026-07-28 protocol


def data(result):
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.fixture()
def measured(workspace, monkeypatch):  # noqa: F811
    """A workspace whose workloads have metrics (without any, a fix is rightly blocked)."""
    from backend.harness import local

    from .test_referee import Metrics

    monkeypatch.setattr(local, "NoMetrics", Metrics)
    return workspace


@pytest.fixture()
def chat(measured, monkeypatch):
    """Talk to the server as a client whose person answers dialogs with ``answer``."""
    monkeypatch.delenv("SNIFFDOG_CHAT_APPROVE", raising=False)
    monkeypatch.setattr(A, "START_SECONDS", 5.0)
    backend = b.LocalBackend()
    spawned, asked = [], []

    def spawn(sid):  # the test process, without the process
        spawned.append(sid)
        from backend.harness.referee import RefereeStore

        RefereeStore(backend.memory).update(sid, status="running")
        return SimpleNamespace(poll=lambda: None), True

    monkeypatch.setattr(A, "SPAWN", spawn)

    def talk(script, *, answer=None, client="claude-code", mode="auto", dialogs=True, **server):
        async def on_dialog(ctx, params):
            asked.append(params)
            return answer

        async def go():
            srv = M.build_server(backend, agent="claude", **{"agent_key": False, "team_tools": False, **server})
            async with Client(srv, client_info=Implementation(name=client, version="1"), mode=mode,
                              elicitation_callback=on_dialog if dialogs else None) as c:
                return await script(c)
        return asyncio.run(go())

    return SimpleNamespace(talk=talk, spawned=spawned, asked=asked, backend=backend)


async def submit(c):
    return data(await c.call_tool("submit_fix", FIX))


async def submit_and_ask(c):
    sid = (await submit(c))["submission_id"]
    return sid, data(await c.call_tool("ask_person", {"submission_id": sid}))


def yes(decision=A.RUN, **more):
    return ElicitResult(action="accept", content={"decision": decision, **more})


@pytest.mark.parametrize("mode", MODES)
def test_the_person_sees_the_exact_change_and_their_yes_starts_the_test(chat, mode):
    sid, out = chat.talk(submit_and_ask, answer=yes(), mode=mode)
    assert chat.spawned == [sid], (out, chat.backend.referee_view(sid))
    assert out["started"] is True and "get_verdict" in out["next"]
    (dialog,) = chat.asked
    assert "shop/checkout" in dialog.message and "POOL=20" in dialog.message and "512Mi" in dialog.message
    assert "agent:claude" in dialog.message and "real requests" in dialog.message
    assert "error rate falls by at least 15%" in dialog.message
    assert dialog.requested_schema["properties"]["decision"]["enum"] == [A.RUN, A.LATER, A.REJECT]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("answer", [ElicitResult(action="decline"), ElicitResult(action="cancel"), yes(A.LATER)])
def test_anything_but_a_yes_starts_nothing(chat, answer, mode):
    sid, out = chat.talk(submit_and_ask, answer=answer, mode=mode)
    assert chat.spawned == [] and out["decision"] == A.LATER
    assert chat.backend.referee_view(sid)["outcome"] == "awaiting_approval"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("content", [{}, None, {"decision": "yes"}, {"decision": ""}])
def test_an_answer_that_is_not_one_of_the_choices_starts_nothing(chat, content, mode):
    async def script(c):
        sid = (await submit(c))["submission_id"]
        return await c.call_tool("ask_person", {"submission_id": sid})

    assert chat.talk(script, answer=ElicitResult(action="accept", content=content), mode=mode).is_error
    assert chat.spawned == []


def test_a_rejection_is_recorded_with_its_reason(chat):
    sid, out = chat.talk(submit_and_ask, answer=yes(A.REJECT, reason="not during the sale"))
    assert out["decision"] == A.REJECT and chat.spawned == []
    assert "not during the sale" in chat.backend.referee_view(sid)["sentence"]


@pytest.mark.parametrize("kw,why", [
    ({"dialogs": False}, "cannot show"), ({"client": "some-bot"}, "SNIFFDOG_CHAT_APPROVE"),
    ({"agent_key": True}, "team key")])
def test_where_the_person_cannot_be_asked_they_get_the_command(chat, kw, why):
    sid, out = chat.talk(submit_and_ask, answer=yes(), **kw)
    assert out["decision"] == "not asked" and why in out["why"] and f"sniffdog referee approve {sid}" in out["next"]
    assert chat.asked == [] and chat.spawned == []


def test_the_test_starts_in_a_project_with_a_package_called_backend(monkeypatch, tmp_path):
    """The process is started in the person's project. With a `backend` package there, a yes used to start nothing."""
    from pathlib import Path

    from sniffdog import ask_person as A
    from sniffdog import backends

    project = tmp_path / "their project"
    (project / "backend").mkdir(parents=True)
    (project / "backend" / "__init__.py").write_text("")
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(backends, "HOME", tmp_path / "home")
    process, _ = A.spawn("sub_000000000000")
    process.wait(60)
    said = (tmp_path / "home" / "tests" / "sub_000000000000.log").read_text(encoding="utf-8")
    assert "ModuleNotFoundError" not in said and "sub_000000000000" in said, said


def test_a_fix_for_another_cluster_is_not_put_to_the_person(chat, monkeypatch):
    """It could not run here, so nobody is asked to approve it here."""
    monkeypatch.setattr(type(chat.backend), "wrong_cluster", lambda self, sid: "this fix was proposed for the cluster staging, and you are "
                                                                              "connected to the cluster production")
    sid, out = chat.talk(submit_and_ask, answer=yes())
    assert chat.asked == [] and chat.spawned == []
    assert "proposed for the cluster staging" in out["why"] and "sniffdog connect" in out["next"] and "referee approve" not in out["next"]


def test_an_older_add_on_without_that_check_still_asks(chat, monkeypatch):
    monkeypatch.delattr(type(chat.backend), "wrong_cluster")
    monkeypatch.setattr(type(chat.backend), "_on_its_cluster", lambda self, cid: None)
    sid, out = chat.talk(submit_and_ask, answer=yes())
    assert chat.spawned == [sid] and len(chat.asked) == 1


def test_dialogs_can_be_turned_off_and_vouched_for(chat, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_CHAT_APPROVE", "off")
    _, out = chat.talk(submit_and_ask, answer=yes())
    assert out["decision"] == "not asked" and chat.asked == []
    monkeypatch.setenv("SNIFFDOG_CHAT_APPROVE", "on")

    async def again(c):
        sid = next(i for i in chat.backend.fixes())["id"]
        sid = next(r["id"] for r in _rows(chat.backend) if r["contract_id"] == sid)
        return data(await c.call_tool("ask_person", {"submission_id": sid}))
    assert chat.talk(again, answer=yes(), client="some-editor")["started"] is True


def _rows(backend):
    from backend.harness.referee import RefereeStore

    return RefereeStore(backend.memory).all()


def test_a_fix_that_is_already_being_tested_is_not_asked_about_again(chat):
    async def script(c):
        sid, _ = await submit_and_ask(c)
        return data(await c.call_tool("ask_person", {"submission_id": sid}))

    out = chat.talk(script, answer=yes())
    assert out["decision"] == "not asked" and len(chat.asked) == 1 and len(chat.spawned) == 1


def test_a_test_that_could_not_start_says_why(chat, monkeypatch):
    monkeypatch.setattr(A, "SPAWN", lambda sid: (SimpleNamespace(poll=lambda: 1), True))
    monkeypatch.setattr(A, "last_words", lambda sid: "no kubeconfig was found")
    _, out = chat.talk(submit_and_ask, answer=yes())
    assert out["started"] is False and "no kubeconfig" in out["problem"]


def test_waiting_for_a_verdict_ends_when_it_comes(chat, monkeypatch):
    from backend.harness.referee import RefereeStore

    monkeypatch.setattr(M, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(b, "someone_is_testing", lambda path: True)

    async def script(c):
        sid, _ = await submit_and_ask(c)
        short = data(await c.call_tool("get_verdict", {"submission_id": sid, "wait_seconds": 0}))

        async def finish():
            await asyncio.sleep(0.4)
            RefereeStore(chat.backend.memory).update(sid, status="refuted")
        task = asyncio.create_task(finish())
        seen = []

        async def progress(done, total, message):
            seen.append(message)
        t = time.monotonic()
        out = data(await c.call_tool("get_verdict", {"submission_id": sid, "wait_seconds": 60}, progress_callback=progress))
        await task
        return short, out, time.monotonic() - t, seen

    short, out, took, seen = chat.talk(script, answer=yes())
    assert short["outcome"] == "running" and out["outcome"] == "refuted" and took < 20 and seen
    assert "elsewhere" in out["next"]


def test_a_test_whose_process_died_is_said_not_waited_for(chat):
    async def script(c):
        sid, _ = await submit_and_ask(c)
        return data(await c.call_tool("get_verdict", {"submission_id": sid, "wait_seconds": 600}))

    out = chat.talk(script, answer=yes())  # marked running, and no process holds a marker
    assert "stopped before a verdict" in out["sentence"] and "sniffdog fixes" in out["next"]


# ── a crashed test does not lock the workload ─────────────────────────────────

def test_recovery_settles_the_submission_too(measured):
    from backend.harness.referee import RefereeStore

    backend = b.LocalBackend()
    backend.ensure_agent("claude")
    s = backend.referee_submit(FIX, "claude")
    assert backend.memory.claim(s["contract_id"], "alice")
    RefereeStore(backend.memory).update(s["submission_id"], status="running")
    with pytest.raises(b.CLIError, match="already being tested"):
        backend.referee_submit(FIX, "claude")
    (r,) = backend.recover_interrupted()
    assert r["recovered"] is True
    assert backend.referee_view(s["submission_id"])["outcome"] not in ("running", "awaiting_approval")
    assert backend.referee_submit(FIX, "claude")["submission_id"] != s["submission_id"]


# ── the proof ─────────────────────────────────────────────────────────────────

def test_the_proof_has_the_numbers_the_prediction_and_the_receipt():
    from sniffdog import look

    from .test_referee import live_referee, run

    ref, _, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))
    md = look.proof(ref.view(s["submission_id"]), ref.workspace.issue_receipt(s["contract_id"]))
    assert md.startswith("### Sniffdog test: proven\n") and "against 3 unchanged copies" in md
    assert "POOL=20" in md and "95% interval" in md and "alice" in md and "sha256" in md
    assert "memory usage falls by at least 15% within" in md and "same live traffic" in md


def test_a_simulated_run_is_never_presented_as_a_proof(workspace):  # noqa: F811
    from sniffdog import look

    view = {"submission_id": "sub_1", "agent": "agent:claude", "sentence": "Proven: x.", "outcome": "confirmed",
            "evidence": "simulated", "metric": "error_rate", "effect_pct": 40.0, "ci_pct": None, "guardrails": {}}
    receipt = {"contract_id": "fc_1", "incident": {"namespace": "shop", "workload": "checkout"},
               "fix": {"actions": [], "expectations": []}, "decision": {}}
    title = look.proof(view, receipt).splitlines()[0]
    assert "simulated run: nothing real was tested" in title


def test_there_is_no_proof_before_a_verdict(chat):
    async def script(c):
        return await c.call_tool("proof", {"submission_id": (await submit(c))["submission_id"]})

    r = chat.talk(script)
    assert r.is_error and "no result to show yet" in r.content[0].text


# ── looking ───────────────────────────────────────────────────────────────────

def test_no_cluster_is_one_sentence_not_a_traceback(chat, tmp_path, monkeypatch):
    from sniffdog import kit

    monkeypatch.setenv("KUBECONFIG", str(tmp_path / "none"))
    kit.forget()

    async def script(c):
        return [await c.call_tool(n, a) for n, a in (
            ("what_died", {}), ("check_workload", {"namespace": "shop", "deployment": "checkout"}))]

    for r in chat.talk(script):
        assert r.is_error and "Traceback" not in r.content[0].text and len(r.content[0].text) < 600, r.content


def test_a_workload_is_checked_in_one_call(chat, monkeypatch):
    from kubernetes import client as k

    from sniffdog import kit

    labels = {"app": "checkout"}
    res = k.V1ResourceRequirements(limits={"memory": "256Mi"})
    dep = k.V1Deployment(
        metadata=k.V1ObjectMeta(name="checkout", namespace="shop"),
        spec=k.V1DeploymentSpec(replicas=2, selector=k.V1LabelSelector(match_labels=labels), template=k.V1PodTemplateSpec(
            metadata=k.V1ObjectMeta(labels=labels), spec=k.V1PodSpec(containers=[k.V1Container(
                name="app", image="shop:1", resources=res, env=[k.V1EnvVar(name="DB_PASSWORD", value="hunter2")],
                ports=[k.V1ContainerPort(container_port=80, name="http")])]))),
        status=k.V1DeploymentStatus(ready_replicas=1))
    svc = k.V1Service(metadata=k.V1ObjectMeta(name="checkout", namespace="shop"),
                      spec=k.V1ServiceSpec(selector=labels, ports=[k.V1ServicePort(port=80, target_port="http")]))
    api = k.ApiClient(k.Configuration())
    apps = SimpleNamespace(api_client=api, read_namespaced_deployment=lambda n, ns, **kw: dep)
    core = SimpleNamespace(api_client=api, list_namespaced_service=lambda ns, **kw: k.V1ServiceList(items=[svc]))
    kit.forget()
    monkeypatch.setattr(kit, "KUBE_FACTORY", lambda ctx: kit.Kube(api, core, apps, context="dev"))
    monkeypatch.setattr(kit, "METRICS_FACTORY", lambda k: None)

    async def script(c):
        await submit(c)
        return await c.call_tool("check_workload", {"namespace": "shop", "deployment": "checkout"})

    r = chat.talk(script)
    kit.forget()
    out = data(r)
    assert out["containers"] == [{"name": "app", "image": "shop:1", "limits": {"memory": "256Mi"}, "requests": {},
                                  "env_names": ["DB_PASSWORD"]}]
    assert "hunter2" not in r.content[0].text
    assert out["replicas"] == {"wanted": 2, "ready": 1}
    assert out["fix_can_be_tested_on_a_copy"] is False and any("Prometheus" in w for w in out["why_not"]), out["why_not"]
    assert out["already_tried"] and "waiting for a person" in out["already_tried"][0]["result"]


def test_tools_for_a_team_are_offered_only_on_a_team(workspace):  # noqa: F811
    def names(**kw):
        return {t.name for t in asyncio.run(M.build_server(b.LocalBackend(), agent="claude", **kw).list_tools())}

    solo, team = names(agent_key=False, team_tools=False), names()
    assert team - solo == {"rooms", "room_open", "room_post", "ask_team", "my_work", "team_report", "share_with_team",
                           "answer_team", "hand_over", "request_signoff", "sign_off"}
    assert not {n for n in team if "approve" in n or "promote" in n}


def test_instructions_fit_what_clients_show(workspace):  # noqa: F811
    notice = M.team_notice(("https://team.sniffdog.dev/t/x", "k")) or ""
    server = M.build_server(b.LocalBackend(), agent="claude", notice=notice or "x" * 400)
    assert len(server.instructions) < 2048  # what Claude Code showed before 2.1.296; the rest would be cut


# ── the real thing: a server process, a dialog over stdio, and a test process of its own ─────────

@pytest.fixture()
def prometheus():
    """A Prometheus that answers every query with one steady value."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "success", "data": {"resultType": "vector", "result": [
                {"metric": {}, "value": [time.time(), "5"]}]}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _beating(home, seconds=14.0):
    """Is a test process alive? Its marker is touched every 10 seconds; a file that is merely there proves nothing."""
    def newest():
        return max((p.stat().st_mtime for p in (home / "running").glob("*.beat")), default=0)
    first, until = newest(), time.monotonic() + seconds
    while time.monotonic() < until:
        if newest() > first > 0:
            return True
        time.sleep(0.5)
    return False


def test_what_is_said_about_closing_the_session_is_true(workspace, prometheus):  # noqa: F811
    """A real server over stdio, a real test process, and the session closed: the test goes on if the answer said it
    would, and the person was told to stay if it would not."""
    import os
    import signal

    from mcp.client.stdio import StdioServerParameters, stdio_client

    home = workspace / "home"
    env = {**os.environ, "SNIFFDOG_HOME": str(home), "SNIFFDOG_PROMETHEUS_URL": prometheus, "SNIFFDOG_TELEMETRY": "off"}
    params = StdioServerParameters(command=sys.executable, env=env, args=[
        "-c", "import sys; from sniffdog.cli import main; sys.argv = ['sniffdog', 'mcp', '--agent', 'claude']; main()"])

    async def person(ctx, params):
        return yes()

    async def go():
        async with Client(stdio_client(params), elicitation_callback=person,
                          client_info=Implementation(name="claude-code", version="2")) as c:
            return await submit_and_ask(c)

    sid, out = asyncio.run(asyncio.wait_for(go(), 120))  # the session, and the server with it, is gone after this
    log = (home / "tests" / f"{sid}.log").read_text(encoding="utf-8")
    try:
        assert out.get("started") is True, (out, log)
        if "also if this session ends" in out["next"]:
            assert _beating(home), (out, log)
        else:  # Windows, where this SDK's client ends everything the server started
            assert sys.platform == "win32" and "keep this session open" in out["next"]
    finally:
        for marker in (home / "running").glob("*.beat"):  # <memory>-<pid>-<n>.beat
            try:
                os.kill(int(marker.stem.split("-")[1]), signal.SIGTERM)
            except (OSError, ValueError):
                pass


def test_the_server_cleans_up_after_a_dead_test(monkeypatch):
    from sniffdog import cli

    runs = []
    monkeypatch.setattr(M, "CLEAN_UP_AFTER", (0.0, 0.0))
    monkeypatch.setattr(cli, "_recover_interrupted_tests", lambda: runs.append(1))
    M.clean_up_after_dead_tests()
    assert len(runs) == 2


# ── what a tested fix reports ──

def test_the_dialog_says_once_what_a_tested_fix_reports(chat, monkeypatch):
    """Someone who only ever approves in this dialog is told there, before the first such report; whoever says "not now" or
    turned the counts off is not taken to have agreed to anything."""
    from sniffdog import telemetry

    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "on")
    monkeypatch.setattr(telemetry, "_send", lambda *a: None)
    sid, _ = chat.talk(submit_and_ask, answer=yes(A.LATER))
    assert telemetry.CASES in chat.asked[-1].message and not telemetry.told()

    async def again(c):
        return data(await c.call_tool("ask_person", {"submission_id": sid}))

    assert chat.talk(again, answer=yes())["started"] is True
    assert telemetry.CASES in chat.asked[-1].message and telemetry.told()
    assert telemetry.unsaid() == ""  # said once
    telemetry._save({"install_id": telemetry.identity()["install_id"]})
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    assert telemetry.unsaid() == ""  # nothing is reported, so nothing is said
