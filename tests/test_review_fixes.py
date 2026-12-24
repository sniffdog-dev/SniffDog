"""Findings of a second review: what an approval shows, when "resolved" and "proven" may be said, what a selector can
reach, what stays hidden, and what an undo and a stop may do."""

import asyncio
import copy
import io
import time
from types import SimpleNamespace as NS

import pytest

from backend.harness import Action, ActionKind, Evidence, FixContract, FixMemory, Outcome
from backend.harness.collab import Workspace
from backend.harness.contract import Comparator, ContainerPatch, Expectation
from backend.harness.health import Health, assess
from backend.harness.masking import MARK, mask_args, mask_config, mask_value
from backend.harness.referee import Referee, Refused
from backend.harness.wording import change_lines

from .kube_fakes import deployment, replica_set, shop
from .test_object_changes import CHANGES, cluster_with_objects, netpol, ready_change, service, state
from .test_resolved import broken, contract, harness, patch, run
from .test_rollback import action as rollback
from .test_rollback import executor, submission
from .test_template_changes import patch as template_patch
from .test_template_changes import strategy


# ── C1: the approval card shows every change ─────────────────────────────────

def card_for(actions, verb="Ship"):
    """The chat's approval card for a submission that holds these actions, as text."""
    from sniffdog import ui
    from sniffdog.agent import Session, change_description

    contract_json = {"hypothesis": "h", "expectations": [], "actions": [a.model_dump(mode="json") for a in actions]}
    backend = NS(referee_contract=lambda sid: contract_json,
                 referee_view=lambda sid: {"on_copy": True, "sentence": "Proven."})
    said = change_description(Session(backend=backend), verb)({"args": {"submission_id": "s"}}, None, None)
    out = io.StringIO()
    chat = ui.ChatUI(ui.make_console(file=out, width=200), thread="t", handle="a", mode="local")
    chat.console.print(chat.approval_card({"name": "ship_change", "description": said}))
    return said, out.getvalue()


@pytest.mark.parametrize("change,shown", [
    (template_patch(command=["sh", "-c", "exec /app --flag"]), "exec /app --flag"),
    (template_patch(probes={"liveness": {"http_get": {"path": "/alive", "port": 81}}}), "/alive"),
    (template_patch(env={"A": "1"}, args=["--serve-all"]), "--serve-all"),
], ids=["command only", "probe only", "mixed with env"])
def test_the_chat_approval_shows_command_args_and_probe_edits(change, shown):
    change = change.model_copy(update={"description": "replaces command nothing"})
    said, card = card_for([change])
    assert shown in card and "replaces command nothing" in card
    assert all(shown not in line for line in card.splitlines() if "note" in line)


def test_the_canary_question_lists_object_changes_as_changes():
    from sniffdog import ui
    from sniffdog.agent import Session, _describe_contract

    c = {"hypothesis": "h", "expectations": [], "actions": [
        a.model_dump(mode="json") for a in (CHANGES["service"], CHANGES["configmap"], CHANGES["networkpolicy"])]}
    said = _describe_contract(Session(backend=NS(fix=lambda cid: {"contract": c, "fix_class": "x",
                                                                  "workload": "shop/checkout"})), "fc_1")
    _, rows = ui.parse_description(said)
    changes = " ".join(value for label, value in rows if label == "change")
    note = " ".join(value for label, value in rows if label == "note")
    for wanted in ("selector becomes", "POOL_SIZE=20", "ingress rules become"):
        assert wanted in changes and wanted not in note, wanted


# ── C2: a problem that comes back is not resolved ────────────────────────────

def stamp(ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


class Periodic:
    """Pods that are ready, and are killed every ``every`` seconds of the harness's clock. Pods that existed before the
    change have already restarted ``before`` times; new ones start at zero."""

    def __init__(self, cluster, clock, *, every, before=9, started=2400, only=lambda pod: True):
        self.clock, self.every, self.before, self.started, self.only = clock, every, before, started, only
        self.born: dict[str, float] = {}
        self.first: set[str] | None = None
        cluster.tick = self

    def __call__(self, pods):
        if self.first is None:
            self.first = {p["metadata"]["name"] for p in pods}
        for p in pods:
            name = p["metadata"]["name"]
            born = self.born.setdefault(name, self.clock())
            count = int((self.clock() - born) // self.every) if self.only(p) else 0
            old = self.before if name in self.first else 0
            if old:
                p["status"]["startTime"] = stamp(self.started)
            for c in p["status"]["containerStatuses"]:
                if c["restartCount"] or not (old + count):
                    continue
                c["restartCount"] = old + count
                c["lastState"] = {"terminated": {"reason": "OOMKilled", "exitCode": 137,
                                                 "finishedAt": stamp(30 if count else 200)}}


def periodic(**kw):
    cluster = shop()
    cluster.kubelet = True
    cluster.objects[("deployment", "shop", "checkout")]["metadata"]["generation"] = 1
    mem = FixMemory()
    h = harness(cluster, mem)
    Periodic(cluster, h._clock, **kw)
    return cluster, mem, h


@pytest.mark.parametrize("change", [strategy(type="RollingUpdate", max_surge=1), template_patch(env={"X": "1"})],
                         ids=["a change that replaces no pod", "a setting that changes nothing"])
def test_a_periodic_crasher_is_never_resolved_by_a_change_that_does_not_fix_it(change):
    cluster, mem, h = periodic(every=240)
    c = contract(mem, change)
    report = run(h.execute(c.id, approved_by="alice", force_before_after=True))
    assert report.outcome is not Outcome.CONFIRMED and report.resolved is not True, report.detail


def test_a_crasher_too_slow_to_watch_is_held_not_guessed():
    cluster, mem, h = periodic(every=7200, before=10, started=72000)
    report = run(h.execute(contract(mem, patch(env={"X": "1"})).id, approved_by="alice", force_before_after=True))
    assert report.status == "held" and "too rarely" in report.detail and not cluster.writes


def test_a_real_fix_of_a_crasher_is_resolved_after_watching_long_enough():
    cluster, mem = broken(image="shop/checkout:2.0", args=["crash"]), FixMemory()
    h = harness(cluster, mem)
    report = run(h.execute(contract(mem, patch(args=["serve"])).id, approved_by="alice", force_before_after=True))
    assert report.resolved is True, (report.detail, report.resolved_detail)
    watched = int(report.resolved_detail.split("healthy for ")[1].split("s:")[0])
    assert watched >= 600


def test_a_liveness_check_that_acts_after_the_soak_is_waited_for():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    late = lambda pod: any(c.get("livenessProbe") for c in pod["spec"]["containers"])  # noqa: E731
    Periodic(cluster, h._clock, every=280, before=0, only=late)
    change = patch(image="a:2", probes={"liveness": {"tcp_port": 9, "initial_delay_seconds": 270}})
    report = run(h.execute(contract(mem, change).id, approved_by="alice", force_before_after=True))
    assert report.outcome is not Outcome.CONFIRMED and report.resolved is not True, report.detail


def test_an_old_unrelated_restart_never_makes_a_metric_fix_resolved():
    cluster, mem = shop(), FixMemory()
    cluster.pods = [{"metadata": {"name": "checkout-a-1", "namespace": "shop", "labels": {"app": "checkout"}},
                     "status": {"containerStatuses": [{"name": "app", "ready": True, "restartCount": 1,
                                                       "state": {"running": {}}, "lastState": {"terminated": {
                                                           "finishedAt": stamp(400)}}}]}}]

    class Better:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            spec = cluster.get("deployment", "checkout")["spec"]["template"]["spec"]
            return (10.0 if spec["containers"][0].get("env") else 90.0) if metric == "cpu_usage" else None

    h = harness(cluster, mem, metrics=Better())
    report = run(h.execute(contract(mem, patch(env={"X": "1"}), metric="cpu_usage").id, approved_by="alice",
                           force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is None, report.resolved_detail


# ── C3: a copy proves something only against the same failure ────────────────

def copy_test(cluster, mem, change=None):
    h = harness(cluster, mem)
    c = contract(mem, change or patch(image="shop/checkout:2.1"), source="agent")
    return run(h.execute(c.id, approved_by="alice")), h


def on_control(do):
    def tick(pods):
        for p in pods:
            if p["metadata"]["labels"].get("sniffdog.io/arm") == "baseline":
                do(p)

    return tick


def pending(pod):
    pod["status"] = {"phase": "Pending", "containerStatuses": [], "conditions": [
        {"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}]}


def test_a_control_that_is_only_pending_proves_nothing():
    cluster, mem = broken(), FixMemory()
    cluster.tick = on_control(pending)
    report, _ = copy_test(cluster, mem)
    assert report.outcome is Outcome.INCONCLUSIVE and cluster.get("deployment", "checkout")[
        "spec"]["template"]["spec"]["containers"][0]["image"] == "shop/checkout:bad"


def test_a_control_that_failed_once_and_recovered_proves_nothing():
    cluster, mem = broken(), FixMemory()
    seen = []

    def recovers(pod):
        seen.append(1)
        if len(seen) > 3:
            pod["status"] = {"phase": "Running", "containerStatuses": [{"name": "app", "ready": True,
                                                                       "restartCount": 0, "state": {"running": {}}}]}

    cluster.tick = on_control(recovers)
    report, _ = copy_test(cluster, mem)
    assert report.outcome is Outcome.INCONCLUSIVE


@pytest.mark.parametrize("fault", [lambda pod: "Unschedulable", lambda pod: "ContainerCreating"],
                         ids=["pending", "not ready"])
def test_trouble_a_copy_cannot_show_is_refused_before_a_test(fault):
    cluster, mem = broken(), FixMemory()
    cluster.why_broken = fault
    ref = Referee(harness(cluster, mem), workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    with pytest.raises(Refused, match="copy"):
        run(ref.submit(submission(change=[{"container": "app", "image": "a:2"}]), agent))


def test_a_restart_is_never_proven_on_health():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)

    async def nothing_to_keep(action):
        return {"replicas": 1, "memory_limits": {}}

    h.executor.snapshot = nothing_to_keep  # a restart reads the API's objects, which these fakes are not
    c = contract(mem, Action(kind=ActionKind.RESTART_DEPLOYMENT, target="checkout", namespace="shop"), source="agent")
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.BLOCKED and "copy" in report.detail


# ── C4: narrowing a selector drops nobody ────────────────────────────────────

def test_a_narrower_selector_that_drops_another_workload_is_refused():
    cluster = shop(labels={"app": "checkout", "version": "v1"})
    cluster.add("deployment", deployment("checkout-v2", labels={"app": "checkout", "version": "v2"}))
    with pytest.raises(Exception, match="checkout-v2"):
        run(executor(cluster).prepare_action(service(selector={"app": "checkout", "version": "v1"})))


# ── C5: what was readable and should not have been ───────────────────────────

SECRET = "hunter2"


@pytest.mark.parametrize("name,value", [
    ("SMTP_PW", SECRET), ("ADMIN_PW", SECRET),
    ("DATABASE_URL", "postgres://u:pa/hunter2@db:5432/x"), ("REDIS_URL", "redis://:p#hunter2@redis:6379"),
    ("SLACK_HOOK", "https://hooks.slack.com/services/T01ABCDEF/B02GHIJKL/hunter2hunter2"),
    ("NOTIFY", "https://discord.com/api/webhooks/1234/hunter2hunter2"),
    ("SENDGRID", "SG.abcdefghijklmnopqrstuv.hunter2hunter2hunter2hunter2"),
    ("STRIPE", "sk_live_hunter2hunter2"),
])
def test_a_value_is_hidden(name, value):
    out = mask_value(name, value)
    assert SECRET not in out and MARK in out, out


@pytest.mark.parametrize("key,text", [
    ("config.json", '{"apiKeys": ["hunter2aaa", "hunter2bbb"], "user": "a"}'),
    ("config.json", '{\n  "apiKeys": [\n    "hunter2aaa",\n    "hunter2bbb"\n  ],\n  "user": "a"\n}'),
    ("conf.yaml", "tokens:\n- hunter2aaa\n- hunter2bbb\nuser: a\n"),
    ("conf.yaml", "passwords:\n- hunter2aaa\nuser: a\n"),
    ("userlist.txt", '"admin" "hunter2"'),
    ("userlist.txt", '"admin" "hunter2"\n"app" "hunter2"\n'),
    ("users.acl", "user default on >hunter2 ~* +@all"),
    ("app.env", "SMTP_PW=hunter2\nuser=a"),
])
def test_a_config_file_entry_is_hidden(key, text):
    out = mask_config(key, text)
    assert SECRET not in out, out
    if "user" in text and "user: a" in text:
        assert "user: a" in out


@pytest.mark.parametrize("command", [
    "mongo -u a -p hunter2", "htpasswd -b /etc/htpasswd admin hunter2", "htpasswd -nb admin hunter2",
    "export PASSWORD 'hunter2'", "echo hunter2 | docker login -u a --password-stdin",
    "printf '%s' hunter2 | docker login --password-stdin",
])
def test_a_password_inside_a_shell_line_is_hidden(command):
    out = mask_args(["sh", "-c", command])
    assert SECRET not in " ".join(out), out


@pytest.mark.parametrize("args", [["mongosh", "-p", SECRET], ["htpasswd", "-b", "file", "admin", SECRET]])
def test_a_password_in_an_argument_list_is_hidden(args):
    assert SECRET not in " ".join(mask_args(args))


@pytest.mark.parametrize("value", ["http://auth:8080/verify", "amqp://rabbit:5672/%2f", "https://example.com/a@b"])
def test_an_address_without_a_password_stays_readable(value):
    assert mask_value("UPSTREAM", value) == value


# ── I1: what the server drops does not stop the undo ─────────────────────────

def drops_zero_values(obj):
    def prune(node):
        if isinstance(node, dict):
            for key in list(node):
                prune(node[key])
                if node[key] in (0, "", [], {}, False) or key == "bogus":
                    del node[key]
        elif isinstance(node, list):
            for item in node:
                prune(item)

    prune(obj.get("spec", {}))


@pytest.mark.parametrize("change", [
    template_patch(probes={"liveness": {"http_get": {"port": 80}, "initial_delay_seconds": 0}}),
    template_patch(args=["serve"], env={"EMPTY": ""}),
    Action(kind=ActionKind.PATCH_SCHEDULING, target="checkout", namespace="shop",
           scheduling={"affinity": {"nodeAffinity": {
               "preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 1, "preference": {"matchExpressions": [
                   {"key": "disk", "operator": "Exists", "values": []}]}}], "bogus": "x"}}}),
], ids=["zero delay", "empty value", "unknown affinity key"])
def test_the_undo_still_works_after_the_server_dropped_what_it_was_given(change):
    cluster = shop()
    cluster.prune = drops_zero_values
    ex = executor(cluster)
    before = cluster.get("deployment", "checkout")["spec"]
    snap = run(ex.snapshot(change))
    assert run(ex.apply(change, snap)).ok
    assert run(ex.apply(change, snap)).ok  # again after a crash: still ours
    cluster.prune = None
    undone = run(ex.rollback(change, snap))
    assert undone.ok and "nothing to undo" not in undone.detail, undone.detail
    assert cluster.get("deployment", "checkout")["spec"] == before


def test_the_harness_keeps_what_the_server_returned():
    cluster, mem = shop(), FixMemory()
    cluster.prune = drops_zero_values
    cluster.kubelet = True
    cluster.why_broken = lambda pod: "ImagePullBackOff"
    h = harness(cluster, mem)
    change = template_patch(probes={"liveness": {"tcp_port": 80, "initial_delay_seconds": 0}})
    report = run(h.execute(contract(mem, change).id, approved_by="alice", force_before_after=True))
    assert report.outcome is not Outcome.CONFIRMED and "NOT UNDONE" not in report.detail
    assert "livenessProbe" not in cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]


# ── I2: a port nothing is known to listen on ─────────────────────────────────

def test_a_numeric_target_no_container_declares_is_not_healthy():
    cluster = shop()
    cluster.kubelet = True
    cluster.objects[("service", "shop", "checkout")]["spec"]["ports"][0]["targetPort"] = 9999
    seen = run(executor(cluster).health("shop", "checkout"))
    assert any("9999" in p for p in seen.problems), seen.problems


def test_a_port_change_on_a_workload_that_declares_no_port_cannot_be_judged():
    cluster, mem = broken(), FixMemory()
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0].pop("ports")
    change = service(ports=[{"port": 80, "target_port": 9999}])
    report = run(harness(cluster, mem).execute(contract(mem, change).id, approved_by="alice",
                                               force_before_after=True))
    assert report.status == "held" and "declares a port" in report.detail and not cluster.writes


# ── I3: a rollback shows every field it writes ───────────────────────────────

def _template(**over):
    return {"spec": {"containers": [{"name": "app", **over.pop("container", {})}], **over}}


@pytest.mark.parametrize("current,other", [
    (_template(container={"securityContext": {"seccompProfile": {"type": "RuntimeDefault"}}}),
     _template(container={"securityContext": {"seccompProfile": {"type": "Unconfined"}}})),
    (_template(), _template(container={"securityContext": {"procMount": "Unmasked"}})),
    (_template(), _template(securityContext={"sysctls": [{"name": "kernel.msgmax", "value": "1"}]})),
    (_template(), _template(securityContext={"appArmorProfile": {"type": "Unconfined"}})),
    (_template(), _template(securityContext={"runAsGroup": 0})),
    (_template(securityContext={"fsGroup": 2000}), _template(securityContext={"fsGroup": 3000})),
    (_template(), _template(securityContext={"supplementalGroups": [999]})),
    (_template(), {"metadata": {"annotations": {"container.apparmor.security.beta.kubernetes.io/app": "unconfined"}},
                   **_template()}),
], ids=["seccomp", "proc mount", "sysctl", "apparmor", "root group", "fs group", "more groups", "apparmor note"])
def test_more_access_covers_the_quiet_fields(current, other):
    from backend.harness.changes import more_access

    assert more_access(current, other)


def test_a_rollback_lists_every_field_it_would_write():
    cluster = shop()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    old = replica_set(dep, "2", image="shop/checkout:1.9", terminationGracePeriodSeconds=5)
    old["spec"]["template"]["spec"]["containers"][0].update(lifecycle={"preStop": {"exec": {"command": ["/bye"]}}},
                                                          workingDir="/srv")
    old["spec"]["template"]["metadata"]["annotations"] = {"checksum/config": "a" * 64}
    cluster.add("replicaset", old)
    pinned = run(executor(cluster).prepare_action(rollback()))
    said = "\n".join(change_lines({"actions": [pinned.model_dump(mode="json")]}))
    for path in ("terminationGracePeriodSeconds", "workingDir", "lifecycle.preStop.exec.command", "/bye",
                 "checksum/config", "containers[app].image"):
        assert path in said, (path, said)


@pytest.mark.parametrize("extra", [
    {"env": [{"name": "API_KEY", "value": "hunter2"}]},
    {"args": ["--password", "hunter2"]},
], ids=["env", "args"])
def test_a_rollback_that_would_write_something_unshowable_is_refused(extra):
    cluster = shop()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    old = replica_set(dep, "2", image="shop/checkout:1.9")
    old["spec"]["template"]["spec"]["containers"][0].update(extra)
    cluster.add("replicaset", old)
    with pytest.raises(Exception, match="credential"):
        run(executor(cluster).prepare_action(rollback()))


# ── I4: stopping the watch keeps a confirmed fix ─────────────────────────────

def test_stopping_during_the_watch_does_not_undo_a_confirmed_fix():
    cluster, mem = broken(), FixMemory()

    class Better:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            image = cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"]
            return (90.0 if image == "shop/checkout:bad" else 10.0) if metric == "cpu_usage" else None

    h = harness(cluster, mem, metrics=Better())
    c = contract(mem, patch(image="a:2"), metric="cpu_usage")

    async def stopped_by_the_person():
        async def stop(seconds):  # what Ctrl-C during the watch does: the run's own task is cancelled
            running.cancel()
            await asyncio.sleep(1)

        h._sleep = stop
        running = asyncio.ensure_future(h.execute(c.id, approved_by="alice", force_before_after=True))
        await running

    with pytest.raises(asyncio.CancelledError):
        run(stopped_by_the_person())
    assert cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "a:2"
    attempt = mem.get_attempt(c.id)
    assert attempt.outcome is Outcome.CONFIRMED and not (attempt.detail.get("resolved") or {}).get("resolved")
    assert run(h.recover_inflight()) == []


# ── I5: Git Bash asks before writing production ──────────────────────────────

@pytest.mark.parametrize("typed,approved", [("", False), ("y", False), ("k7", True)])
def test_git_bash_needs_the_typed_code_before_a_change_to_production(monkeypatch, typed, approved):
    from typer.testing import CliRunner

    from sniffdog import cli, referee_cli

    calls = []

    class Backend:
        def referee_view(self, sid):
            return {"on_copy": False, "submission_id": sid, "words": "improved", "sentence": "x", "agent": "a"}

        def referee_contract(self, sid):
            return {"actions": [CHANGES["service"].model_dump(mode="json")]}

        def referee_approve(self, sid, **kw):
            calls.append(kw)

    monkeypatch.setattr(referee_cli, "_env", lambda: (Backend(), cli.console, lambda fn: fn()))
    monkeypatch.setattr(cli, "_can_prompt", lambda: False)
    monkeypatch.setattr(cli, "_unattended", lambda: False)
    monkeypatch.setattr(cli, "_msys_terminal", lambda stream: True)
    monkeypatch.setattr(cli, "_code", lambda: "k7")
    CliRunner().invoke(referee_cli.referee_app, ["approve", "sub_1"], input=typed + "\n")
    assert bool(calls) is approved


# ── never "proven" without a copy ────────────────────────────────────────────

def test_a_before_and_after_result_is_never_reported_as_proven(monkeypatch):
    from sniffdog import backends, guard_context, telemetry

    sent = []
    monkeypatch.setattr(telemetry, "event", lambda name, **props: sent.append(props["outcome"]))
    cluster, mem = broken(), FixMemory()
    report = run(harness(cluster, mem).execute(contract(mem, patch(image="a:2")).id, approved_by="alice",
                                               force_before_after=True))
    result = report.to_dict()
    assert result["outcome"] == "confirmed" and result["tested_on_copy"] is False
    backends._report_verdict(result, via="canary")
    backends._report_verdict({"outcome": "confirmed", "evidence": "canary"}, via="referee")
    assert sent == ["improved", "improved"]
    words = guard_context.outcome_words("confirmed", {"actions": []}, evidence="canary")
    assert words == "improved, not tested on a copy"


def test_an_opted_in_before_and_after_test_is_not_called_proven(monkeypatch):
    from .test_referee import referee, sub

    monkeypatch.setenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "shop")
    ref, agent = referee()

    class Down:
        def list_metrics(self, entity):
            return ["error_rate", "p99_latency", "restart_count"]

        async def read(self, entity, metric):
            return 1.0 if not ref.harness.executor.applied else 0.1

    clock = [0.0]

    async def sleep(seconds):
        clock[0] += seconds

    ref.harness.metrics, ref.harness._clock, ref.harness._sleep = Down(), lambda: clock[0], sleep
    ref.harness.executor.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]
    r = run(ref.submit(sub(), agent))
    out = run(ref.approve(r["submission_id"], "alice"))
    assert out["outcome"] == "confirmed" and out["tested_on_copy"] is False
    assert out["verdict"]["words"] == "improved" and not out["verdict"]["sentence"].startswith("Proven")
    assert ref.scorecard()["agent:bits"]["proven"] == 0


# ── smaller ones ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("rules,word", [
    ({"ingress": []}, "blocks all incoming traffic"), ({"egress": []}, "blocks all outgoing traffic"),
    ({"ingress": [{"from": []}]}, "allows all incoming traffic"),
    ({"ingress": [{"ports": [{"port": 80}]}]}, "from anywhere"),
])
def test_a_policy_that_blocks_or_opens_everything_says_so(rules, word):
    said = "\n".join(change_lines({"actions": [netpol(**rules).model_dump(mode="json")]}))
    assert word in said, said


def test_an_apply_refused_for_drift_says_nothing_changed():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    c = contract(mem, patch(args=["serve"]))
    assert run(h.execute(c.id, force_before_after=True)).status == "awaiting_approval"
    cluster.objects[("deployment", "shop", "checkout")]["spec"]["template"]["spec"]["containers"][0]["args"] = ["x"]
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.FAILED_TO_APPLY
    assert "NOT UNDONE" not in report.detail and "nothing was changed" in report.detail
    assert not mem.get_attempt(c.id).detail.get("undo_failed")


def test_a_resolved_fix_counts_as_what_fixed_it(monkeypatch):
    from sniffdog import afterlife, guard_context

    monkeypatch.setattr(guard_context, "fixes_for",
                        lambda ns, dep, limit=5: [{"what": "image → a:2", "result": "resolved"}])
    died = NS(cause="oom", change=None, memory=None, namespace="shop", workload="checkout", container="app",
              headline=lambda: "out of memory", exit_code=137, message="", last_words=[], recurrence="",
              ref="shop/checkout", deaths=2, lower_bound=False, first=1.0, last=2.0, still_dying=False, pods=[])
    assert "What fixed it: image → a:2" in afterlife.scenario(died, [died])["told"]


def test_health_without_restarts_is_unchanged():
    seen = assess({"metadata": {}, "spec": {"replicas": 1, "template": {"spec": {"containers": []}}},
                   "status": {"updatedReplicas": 1, "replicas": 1, "readyReplicas": 1, "availableReplicas": 1}},
                  [], [], now=time.time())
    assert seen.problems == [] and not seen.restarting
    assert Health().kinds == [] and copy.deepcopy(seen.to_dict())["restart_only"] is False
    assert FixContract and Comparator and Expectation and ContainerPatch and MARK and state and ready_change


def test_a_watch_a_dead_process_left_is_closed_at_the_next_start():
    cluster, mem = broken(), FixMemory()

    class Better:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            image = cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"]
            return (90.0 if image == "shop/checkout:bad" else 10.0) if metric == "cpu_usage" else None

    h = harness(cluster, mem, metrics=Better())
    c = contract(mem, patch(image="a:2"), metric="cpu_usage")  # a metric confirms it; health is watched after

    async def dies():
        tick = h._sleep

        async def stop(seconds):
            if mem.get_attempt(c.id).status != "finished":
                return await tick(seconds)  # still being checked
            running.cancel()  # confirmed, and now being watched
            await asyncio.sleep(1)

        async def nothing(thread, reason):
            return None

        h._sleep, settle, h._settle = stop, h._settle, nothing  # a killed process cleans up nothing
        running = asyncio.ensure_future(h.execute(c.id, approved_by="alice", force_before_after=True))
        with pytest.raises(asyncio.CancelledError):
            await running
        h._settle = settle
        told = []
        h.subscribe(told.append)
        assert await h.recover_inflight() == []  # nothing was rolled back
        return told

    told = run(dies())
    assert [e["metadata"]["outcome"] for e in told if e["type"] == "verdict"] == ["confirmed"]
    assert mem.watching_attempts() == []
    assert cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] == "a:2"


def test_startup_looks_for_a_watch_to_close(tmp_path, monkeypatch):
    from sniffdog import backends

    monkeypatch.setattr(backends, "HOME", tmp_path)
    backend = backends.LocalBackend(memory_path=str(tmp_path / "memory.sqlite3"))
    c = contract(backend.memory, patch(image="a:2"))
    backend.memory.record_outcome(c.id, Outcome.CONFIRMED, Evidence.CANARY, {"watching": True})
    closed = []

    async def recover(leave=()):
        closed.append(1)
        return []

    monkeypatch.setattr(backend, "harness", lambda: NS(executor=object(), recover_inflight=recover))
    monkeypatch.setattr(backend, "_run", lambda work: run(work(backend.harness())))
    assert backend.recover_interrupted() == [] and closed == [1]


def test_a_password_in_an_address_without_a_scheme_is_hidden():
    assert SECRET not in mask_value("BOOTSTRAP", "user:hunter2@host:5432")
    for plain in ("nginx:1.25@sha256:" + "4f" * 32, "ops@example.com", "git@github.com:org/repo.git"):
        assert mask_value("X", plain) == plain, plain


def test_a_hidden_list_leaves_the_rest_of_the_file_readable():
    assert mask_config("config.json", '{"apiKeys": ["hunter2aaa", "hunter2bbb"]}') == '{"apiKeys": [REDACTED]}'


def _rollback_to(old_extra, new_extra):
    """What preparing a rollback says, when the running container has ``new_extra`` and the earlier one ``old_extra``."""
    cluster = shop()
    dep = cluster.objects[("deployment", "shop", "checkout")]
    dep["spec"]["template"]["spec"]["containers"][0].update(new_extra)
    old = replica_set(dep, "2", image="shop/checkout:1.9")
    old["spec"]["template"]["spec"]["containers"][0].update(old_extra)
    cluster.add("replicaset", old)
    pinned = run(executor(cluster).prepare_action(rollback()))
    return "\n".join(change_lines({"actions": [pinned.model_dump(mode="json")]}))


def test_a_rollback_knows_which_program_the_arguments_are_for():
    with pytest.raises(Exception, match="credential"):
        _rollback_to({"command": ["redis-cli"], "args": ["-a", "hunter2"]}, {"command": ["redis-cli"], "args": ["ping"]})


def test_an_unchanged_password_stays_hidden_and_does_not_block_the_rollback():
    said = _rollback_to({"args": ["--password", "hunter2", "--log=info"]},
                        {"args": ["--password", "hunter2", "--log=debug"]})
    assert "--log=info" in said and "--log=debug" in said and SECRET not in said


def test_closing_a_watch_does_not_depend_on_the_last_checkpoint():
    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    c = contract(mem, patch(image="a:2"))
    mem.record_outcome(c.id, Outcome.CONFIRMED, Evidence.CANARY, {"watching": True, "detail": "held"}, approved_by="a")
    assert run(h.recover_inflight()) == [] and mem.watching_attempts() == []
    assert mem.get_attempt(c.id).outcome is Outcome.CONFIRMED


def test_an_error_during_the_watch_keeps_the_confirmed_fix_and_says_not_shown():
    cluster, mem = broken(), FixMemory()

    class Flaky:
        def list_metrics(self, entity):
            return ["cpu_usage"]

        async def read(self, entity, metric):
            if metric == "error_rate":
                raise RuntimeError("metrics are down")
            image = cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"]
            return (90.0 if image == "shop/checkout:bad" else 10.0) if metric == "cpu_usage" else None

    h = harness(cluster, mem, metrics=Flaky())
    report = run(h.execute(contract(mem, patch(image="a:2"), metric="cpu_usage").id, approved_by="alice",
                           force_before_after=True))
    assert report.outcome is Outcome.CONFIRMED and report.resolved is None
    assert "could not be checked" in report.resolved_detail


@pytest.mark.parametrize("command", [
    "su --user app -c 'serve >/var/log/app.log'", "echo checking | grep login", "printf ready | tee /tmp/login.log",
])
def test_an_ordinary_shell_line_stays_readable(command):
    assert mask_args(["sh", "-c", command]) == ["sh", "-c", command]


@pytest.mark.parametrize("command", [
    "redis-cli ACL SETUSER bob on >hunter2", "echo hunter2 | helm registry login r.io -u a --password-stdin",
    "echo hunter2 | gh auth login --with-token",
])
def test_the_narrower_rules_still_hide_passwords(command):
    assert SECRET not in " ".join(mask_args(["sh", "-c", command]))


# ── submit and approve agree on how a fix will be tested ─────────────────────

@pytest.mark.parametrize("fault", ["ContainerCreating", "Unschedulable"], ids=["not ready", "pending"])
def test_in_a_fallback_namespace_a_fix_a_copy_cannot_show_is_offered_and_run_as_before_and_after(monkeypatch, fault):
    monkeypatch.setenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "shop")
    cluster, mem = broken(), FixMemory()
    cluster.why_broken = lambda spec: None if spec["containers"][0]["image"] == "a:2" else fault
    ref = Referee(harness(cluster, mem), workspace=Workspace(mem))
    agent, _ = ref.workspace.create_agent("bits")
    r = run(ref.submit(submission(change=[{"container": "app", "image": "a:2"}]), agent))
    sid = r["submission_id"]
    assert r["status"] == "awaiting_approval" and r["verification"] == "canary" and r["tested_on_copy"] is False, r
    assert "deployment itself" in r["reason"]
    view = ref.view(sid)
    assert view["on_copy"] is False and "can't show this fix on a copy" in view["sentence"], view["sentence"]
    with pytest.raises(Refused, match="deployment itself|changes production"):
        run(ref.approve(sid, "alice"))  # nobody said they were told it changes production
    assert image_of(cluster) == "shop/checkout:bad"
    out = run(ref.approve(sid, "alice", changes_production=True))
    assert out["outcome"] == "confirmed" and out["tested_on_copy"] is False and image_of(cluster) == "a:2", out


def image_of(cluster):
    return cluster.get("deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"]
