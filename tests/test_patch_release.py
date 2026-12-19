"""An undo only takes back its own change and says when it could not; errors and log lines carry no credentials."""

import asyncio
import copy
import json

import pytest
from kubernetes.client.exceptions import ApiException

from backend.harness import Action, ActionKind, K8sDeploymentExecutor
from backend.harness.contract import ContainerPatch
from backend.harness.redaction import redact_text

SECRET = "hunter2-plant"


def run(coro):
    return asyncio.run(coro)


class Conflict(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__(f"({status}) refused")
        self.status = status


class Doc(dict):
    """A dict that also reads by attribute, as the client library's objects do."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return _doc(self.get(name))


def _doc(value):
    if isinstance(value, dict):
        return Doc(value)
    return [_doc(v) for v in value] if isinstance(value, list) else value


class Apps:
    """One Deployment, patched and versioned the way the API server does it."""

    def __init__(self) -> None:
        self.dep = {"metadata": {"name": "web", "uid": "u1", "resourceVersion": "1"}, "spec": {
            "replicas": 2, "template": {"spec": {"containers": [
                {"name": "app", "image": "shop/web:1", "resources": {"limits": {"memory": "512Mi"}}}]}}}}
        self.before_write = None  # what somebody else does just before the next write lands
        self.normalize = lambda dep: None  # what the server drops or rewrites of what it is given

    def read_namespaced_deployment(self, name, ns):
        return Doc(copy.deepcopy(self.dep))

    def edit(self, change) -> None:
        change(self.dep)
        self.dep["metadata"]["resourceVersion"] = str(int(self.dep["metadata"]["resourceVersion"]) + 1)

    def _write(self, body, dry_run):
        if self.before_write and not dry_run:
            theirs, self.before_write = self.before_write, None
            self.edit(theirs)
        new = copy.deepcopy(self.dep)
        if isinstance(body, list):
            for op in body:
                *path, last = [int(p) if p.isdigit() else p for p in op["path"].strip("/").split("/")]
                holder = new
                for part in path:
                    holder = holder[part]
                if op["op"] == "test" and holder[last] != op["value"]:
                    raise Conflict(422)
                if op["op"] != "test":
                    holder[last] = copy.deepcopy(op["value"])
        else:
            meant = body.get("metadata") or {}
            if any(meant[k] != new["metadata"].get(k) for k in ("resourceVersion", "uid") if k in meant):
                raise Conflict(409)
            spec = body.get("spec") or {}
            if "replicas" in spec:
                new["spec"]["replicas"] = spec["replicas"]
            for patch in ((spec.get("template") or {}).get("spec") or {}).get("containers") or []:
                target = next(c for c in new["spec"]["template"]["spec"]["containers"] if c["name"] == patch["name"])
                for key, value in patch["resources"]["limits"].items():
                    target["resources"]["limits"][key] = value
        self.normalize(new)
        if not dry_run:
            self.dep = new
            self.edit(lambda d: None)
        return copy.deepcopy(new)

    def patch_namespaced_deployment(self, name, ns, body, dry_run=None):
        return self._write(body, dry_run)

    def patch_namespaced_deployment_scale(self, name, ns, body, dry_run=None):
        return self._write(body, dry_run)


def container(**fields):
    return Action(kind=ActionKind.PATCH_CONTAINER, target="web", namespace="shop",
                  container_patch=ContainerPatch(container="app", **fields))


CHANGES = {
    "env": container(env={"MODE": "a"}),
    "image": container(image="shop/web:2"),
    "resources": container(resources={"limits": {"cpu": "1"}}),
    "memory limit": Action(kind=ActionKind.PATCH_MEMORY_LIMIT, target="web", namespace="shop",
                           params={"increase_pct": 50}),
    "scale": Action(kind=ActionKind.SCALE_DEPLOYMENT, target="web", namespace="shop", params={"replicas": 4}),
}


def applied(change, apps=None):
    apps = apps or Apps()
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    assert run(ex.dry_run(change, snap)).ok and run(ex.apply(change, snap)).ok
    return apps, ex, snap


def theirs(kind):
    """A later edit of the very thing the change wrote."""
    def edit(dep):
        c = dep["spec"]["template"]["spec"]["containers"][0]
        if kind == "scale":
            dep["spec"]["replicas"] = 7
        elif kind == "memory limit":
            c["resources"]["limits"]["memory"] = "3Gi"
        else:
            c["image"] = "theirs:9"

    return edit


def what_is_there(apps, kind):
    c = apps.dep["spec"]["template"]["spec"]["containers"][0]
    return (apps.dep["spec"]["replicas"] if kind == "scale" else
            c["resources"]["limits"]["memory"] if kind == "memory limit" else c["image"])


THEIR_VALUE = {"env": "theirs:9", "image": "theirs:9", "resources": "theirs:9", "memory limit": "3Gi", "scale": 7}


@pytest.mark.parametrize("kind", list(CHANGES))
def test_an_undo_never_overwrites_a_later_edit(kind):
    change = CHANGES[kind]
    apps, ex, snap = applied(change)
    apps.edit(theirs(kind))
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "by hand" in undone.detail, undone.detail
    assert what_is_there(apps, kind) == THEIR_VALUE[kind]


@pytest.mark.parametrize("kind", list(CHANGES))
def test_an_undo_with_nobody_else_editing_still_restores_everything(kind):
    change = CHANGES[kind]
    before = Apps().dep["spec"]
    apps, ex, snap = applied(change)
    undone = run(ex.rollback(change, snap))
    assert undone.ok and apps.dep["spec"] == before, undone.detail
    assert run(ex.rollback(change, snap)).ok  # asked twice, nothing is lost


def rewrites(dep):
    c = dep["spec"]["template"]["spec"]["containers"][0]
    for entry in c.get("env") or []:
        if entry.get("value") == "":
            del entry["value"]
    if (c.get("resources") or {}).get("limits", {}).get("cpu") == "0.7":
        c["resources"]["limits"]["cpu"] = "700m"


@pytest.mark.parametrize("change", [container(env={"EMPTY": ""}), container(resources={"limits": {"cpu": "0.7"}})],
                         ids=["empty env", "cpu rewritten"])
def test_what_the_server_drops_or_rewrites_is_still_this_change(change):
    apps = Apps()
    apps.normalize = rewrites
    apps, ex, snap = applied(change, apps)
    undone = run(ex.rollback(change, snap))
    assert undone.ok and apps.dep["spec"] == Apps().dep["spec"], undone.detail


@pytest.mark.parametrize("kind", list(CHANGES))
def test_an_edit_landing_just_before_the_undo_is_kept(kind):
    change = CHANGES[kind]
    apps, ex, snap = applied(change)
    apps.before_write = theirs(kind)
    undone = run(ex.rollback(change, snap))
    assert not undone.ok, undone.detail
    assert what_is_there(apps, kind) == THEIR_VALUE[kind]


def test_a_change_of_status_alone_does_not_stop_the_undo():
    change = CHANGES["env"]
    apps, ex, snap = applied(change)
    apps.before_write = lambda dep: dep.setdefault("status", {}).update(readyReplicas=1)
    undone = run(ex.rollback(change, snap))
    assert undone.ok and "env" not in apps.dep["spec"]["template"]["spec"]["containers"][0], undone.detail


@pytest.mark.parametrize("kind", list(CHANGES))
def test_a_deployment_made_again_under_the_same_name_is_left_alone(kind):
    change = CHANGES[kind]
    apps, ex, snap = applied(change)
    apps.edit(lambda dep: dep["metadata"].update(uid="u2"))
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "made again" in undone.detail, undone.detail


def test_a_container_added_in_front_is_said_plainly():
    change = CHANGES["env"]
    apps, ex, snap = applied(change)
    mesh = {"name": "mesh", "image": "mesh:1"}
    apps.edit(lambda dep: dep["spec"]["template"]["spec"]["containers"].insert(0, mesh))
    undone = run(ex.rollback(change, snap))
    assert not undone.ok and "containers were added or moved" in undone.detail, undone.detail
    assert apps.dep["spec"]["template"]["spec"]["containers"][0] == mesh


# ── an undo that did not happen is never reported as one that did ─────────────

def test_a_refused_undo_is_reported_as_not_undone():
    from backend.harness.executors import ActionResult
    from backend.harness.receipts import build, render_markdown

    from .test_referee import live_referee

    ref, ex, s = live_referee("real_fix")
    run(ref.approve(s["submission_id"], by="alice"))

    async def left_alone(action, snap):
        return ActionResult(False, "the memory limit was changed by someone else since, so it is left as it is: check "
                                   "it by hand")

    ex.rollback = left_alone
    ex._on_apply = None  # in production the change does not help, so it is to be undone
    events = []
    ref.harness.subscribe(events.append)
    out = run(ref.promote(s["submission_id"], approved_by="alice"))
    assert out["outcome"] in ("refuted", "aborted", "inconclusive"), out
    assert "NOT UNDONE" in out["detail"] and out["promotion"] == "failed"
    view = out["verdict"]
    assert "could not be undone" in view["sentence"] and "rolled back" not in view["sentence"].lower()
    assert view["words"] == "not undone" and view["production_touched"] is True
    assert any(e["type"] == "needs_attention" for e in events)
    attempt = ref.harness.memory.get_attempt(ref.store.get(s["submission_id"])["promotion_contract_id"])
    assert "NOT UNDONE" in render_markdown(build(attempt, None))


# ── API errors are passed on without what they quote ──────────────────────────

def api_error(message: str) -> ApiException:
    error = ApiException(status=422, reason="Unprocessable Entity")
    error.body = json.dumps({"kind": "Status", "message": message, "reason": "Invalid", "code": 422})
    error.headers = {"Audit-Id": "3beb895a"}
    return error


def quoted_dump() -> str:
    obj = {"spec": {"containers": [{"env": [{"name": "DB_PASSWORD", "value": SECRET}], "args": ["--password", SECRET]}]}}
    return (f'"" is invalid: patch: Invalid value: {json.dumps(json.dumps(obj))}: json: cannot unmarshal string into Go '
            "struct field Affinity of type v1.NodeAffinity")


GO_DUMP = ('Deployment.apps "web" is invalid: spec.template.spec.containers: Invalid value: []core.Container{'
           'core.Container{Name:"app", Env:[]core.EnvVar{core.EnvVar{Name:"X", Value:"' + SECRET
           + '"}}}}: must be unique')


@pytest.mark.parametrize("message,said", [(quoted_dump(), "cannot unmarshal string"), (GO_DUMP, "must be unique")],
                         ids=["quoted object", "struct dump"])
def test_an_api_error_is_passed_on_without_the_object(message, said):
    apps = Apps()
    ex = K8sDeploymentExecutor(apps)
    change = CHANGES["image"]
    snap = run(ex.snapshot(change))

    def refuse(*a, **kw):
        raise api_error(message)

    apps.patch_namespaced_deployment = refuse
    for result in (run(ex.dry_run(change, snap)), run(ex.apply(change, snap)), run(ex.dry_run_rollback(change, snap))):
        assert not result.ok and SECRET not in result.detail, result.detail
        assert said in result.detail and "422" in result.detail and len(result.detail) < 800
        assert "Audit-Id" not in result.detail and "HTTP response" not in result.detail


def test_a_failed_test_copy_does_not_quote_the_object_either():
    from .test_causal_canary import add, rig
    from .harness_helpers import contract

    h, ex, mem, events = rig("real_fix")

    async def refuse(*a, **kw):
        raise api_error(quoted_dump())

    ex.create_arms = refuse
    c = add(mem, contract(cid="fc_dump", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert "could not create canary arms" in report.detail and SECRET not in report.detail, report.detail
    assert SECRET not in json.dumps(events, default=str) + json.dumps(mem.get_attempt(c.id).detail, default=str)


# ── a password inside JSON inside a log line ─────────────────────────────────

@pytest.mark.parametrize("line", [
    json.dumps({"msg": "cfg", "body": json.dumps({"password": SECRET})}),
    json.dumps({"a": json.dumps({"b": json.dumps({"api_key": SECRET})})}),
    json.dumps({"body": json.dumps({"env": [{"name": "DB_PASSWORD", "value": SECRET}]})}),
    json.dumps({"body": json.dumps({"password": 12345678901})}),
    json.dumps({"body": json.dumps({"password": SECRET})})[:45],  # a long line, cut off
], ids=["once", "twice", "name and value", "number", "cut off"])
def test_a_password_in_json_inside_json_is_hidden(line):
    out = redact_text(line)[0]
    assert SECRET[:8] not in out and "12345678901" not in out, out


@pytest.mark.parametrize("line", [
    r'{"body":"{\"user\":\"alice\",\"path\":\"/login\"}"}', r'{"body":"{\"token_type\":null}"}',
    'retrying: {"attempts": 3, "name": "DB_HOST", "value": "db"}',
])
def test_an_ordinary_line_stays_readable(line):
    assert redact_text(line)[0] == line


# ── a change is not applied over an edit made after it was read ───────────────

@pytest.mark.parametrize("kind", list(CHANGES))
def test_a_change_is_refused_when_the_thing_was_edited_after_it_was_read(kind):
    apps, change = Apps(), CHANGES[kind]
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    assert run(ex.dry_run(change, snap)).ok
    apps.edit(theirs(kind))
    there = copy.deepcopy(apps.dep["spec"])
    done = run(ex.apply(change, snap))
    assert not done.ok and "nothing was written" in done.detail and done.data.get("attempted") is False, done.detail
    assert apps.dep["spec"] == there


def test_a_memory_raise_is_refused_when_anything_else_in_the_container_was_edited():
    apps, change = Apps(), CHANGES["memory limit"]
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    apps.edit(theirs("image"))
    done = run(ex.apply(change, snap))
    assert not done.ok and "nothing was written" in done.detail, done.detail


@pytest.mark.parametrize("kind", list(CHANGES))
def test_an_edit_landing_just_before_the_write_stops_the_change(kind):
    apps, change = Apps(), CHANGES[kind]
    ex = K8sDeploymentExecutor(apps)
    snap = run(ex.snapshot(change))
    apps.before_write = theirs(kind)
    done = run(ex.apply(change, snap))
    assert not done.ok, done.detail
    assert what_is_there(apps, kind) == THEIR_VALUE[kind]


@pytest.mark.parametrize("kind", list(CHANGES))
def test_applying_again_after_a_crash_is_still_allowed(kind):
    change = CHANGES[kind]
    apps, ex, snap = applied(change)
    assert run(ex.apply(change, snap)).ok


def _harness(apps):
    from backend.harness import FixHarness, FixMemory

    from .harness_helpers import FakeClock, prediction

    class Metrics:
        def list_metrics(self, entity):
            return ["error_rate"]

        async def read(self, entity, metric):
            return 40.0

    clock, memory = FakeClock(), FixMemory()
    harness = FixHarness(memory, [], Metrics(), K8sDeploymentExecutor(apps), clock=clock.now, sleep=clock.sleep,
                         poll_interval=5.0)
    return harness, memory, prediction


def test_an_edit_during_the_approval_wait_stops_the_change_and_nothing_is_undone():
    from backend.harness import Outcome

    from .harness_helpers import contract

    apps = Apps()
    h, mem, prediction = _harness(apps)
    c = contract(cid="fc_wait", within=60, sustain=10, abort=False).model_copy(update={"actions": [
        container(env={"MODE": "a"})], "entity_id": "k8s/shop/web"})
    mem.record_incident(prediction(pid=c.incident_id, entity_name="web"))
    mem.add_proposed(c)
    assert run(h.execute(c.id, force_before_after=True)).status == "awaiting_approval"
    apps.edit(theirs("image"))
    report = run(h.decide(c.id, approved_by="alice"))
    assert report.outcome is Outcome.FAILED_TO_APPLY, report.detail
    assert "nothing was written" in report.detail and "NOT UNDONE" not in report.detail and report.rollbacks == []
    assert what_is_there(apps, "image") == "theirs:9"


def test_a_refused_change_is_not_described_as_applied_and_rolled_back(monkeypatch):
    from backend.harness.executors import ActionResult

    from .test_referee import referee, sub

    monkeypatch.setenv("SNIFFDOG_REFEREE_FALLBACK_NAMESPACES", "shop")
    ref, agent = referee()
    ref.harness.executor.unsafe_to_clone[("shop", "checkout")] = ["no Service selects it"]

    async def refuse(action, snap):
        return ActionResult(False, "apply refused: the container was changed by someone else since; nothing was written",
                            {"attempted": False})

    ref.harness.executor.apply = refuse
    s = run(ref.submit(sub(), agent))
    out = run(ref.approve(s["submission_id"], by="alice"))
    assert out["outcome"] == "failed_to_apply" and out["production_touched"] is False, out
    assert out["verdict"]["production_touched"] is False and "rolled back" not in out["verdict"]["sentence"]
    assert "Nothing was changed" in out["verdict"]["sentence"]


# ── `sniffdog try` puts back only what its command left ───────────────────────

def _dep(image="web:1", replicas=2, revision="1", uid="u1", name="web"):
    return {"metadata": {"name": name, "uid": uid, "generation": 1,
                         "annotations": {"deployment.kubernetes.io/revision": revision}},
            "spec": {"replicas": replicas, "template": {"metadata": {"labels": {"app": name}},
                                                        "spec": {"containers": [{"name": "app", "image": image}]}}}}


class TryApps:
    def __init__(self, dep) -> None:
        self.dep, self.writes = copy.deepcopy(dep), []

    def read_namespaced_deployment(self, name, ns):
        if self.dep is None:
            raise ApiException(status=404, reason="Not Found")
        return copy.deepcopy(self.dep)

    def replace_namespaced_deployment(self, name, ns, body):
        self.writes.append("replace")
        self.dep = copy.deepcopy(body)

    def delete_namespaced_deployment(self, name, ns, propagation_policy=None):
        self.writes.append("delete")
        self.dep = None


def _tried(before, after):
    """(clients, the change `try` recorded) for a command that took ``before`` to ``after``."""
    from backend.harness import undo as U

    after = copy.deepcopy(after)
    after["metadata"]["generation"] = 2  # as the server does on a change of spec
    apps = TryApps(after)
    changes = U.diff(U.snapshot([before] if before else []), U.snapshot([after]))
    (change,) = changes
    change = U.Change.from_dict(json.loads(json.dumps(change.to_dict())))  # as it is kept between commands
    return U.Clients(apps=apps, core=None), apps, change


def _image(apps):
    return apps.dep["spec"]["template"]["spec"]["containers"][0]["image"]


def test_try_undo_restores_what_the_command_changed():
    from backend.harness import undo as U

    clients, apps, change = _tried(_dep(), _dep(image="web:2", replicas=4, revision="2"))
    ok, said = U.undo_change(clients, "shop", change)
    assert ok and _image(apps) == "web:1" and apps.dep["spec"]["replicas"] == 2, said


def test_try_undo_leaves_a_later_edit_alone_unless_forced():
    from backend.harness import undo as U

    clients, apps, change = _tried(_dep(), _dep(image="web:2", revision="2"))
    apps.dep["spec"]["template"]["spec"]["containers"][0]["image"] = "theirs:9"
    ok, said = U.undo_change(clients, "shop", change)
    assert not ok and "changed again" in said and _image(apps) == "theirs:9" and not apps.writes, said
    ok, said = U.undo_change(clients, "shop", change, force=True)
    assert ok and _image(apps) == "web:1", said


def test_try_undo_restores_the_template_and_keeps_replicas_an_autoscaler_moved():
    from backend.harness import undo as U

    clients, apps, change = _tried(_dep(), _dep(image="web:2", replicas=4, revision="2"))
    apps.dep["spec"]["replicas"] = 9
    ok, said = U.undo_change(clients, "shop", change)
    assert not ok and _image(apps) == "web:1" and apps.dep["spec"]["replicas"] == 9 and "replicas" in said, said


def test_try_undo_keeps_a_deployment_it_created_and_somebody_then_edited():
    from backend.harness import undo as U

    clients, apps, change = _tried(None, _dep())
    apps.dep["spec"]["template"]["spec"]["containers"][0]["image"] = "theirs:9"
    ok, said = U.undo_change(clients, "shop", change)
    assert not ok and apps.dep is not None and not apps.writes, said


def test_try_undo_leaves_a_configmap_edited_since(monkeypatch):
    from backend.harness import undo as U

    def cm(value):
        obj = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "cfg", "uid": "c1"}, "data": {"MODE": value}}
        return {("configmap", "cfg"): {"resource": "configmap", "name": "cfg", "uid": "c1",
                                       "print": U.fingerprint("configmap", obj), "object": obj}}

    (change,) = U.diff_others(cm("a"), cm("b"))
    sent = []
    monkeypatch.setattr(U, "read_other", lambda *a: {"metadata": {"uid": "c1", "resourceVersion": "7"}, "data": {"MODE": "theirs"}})
    monkeypatch.setattr(U, "_send", lambda *a, **k: sent.append(a))
    ok, said = U.undo_change(U.Clients(apps=None, core=None), "shop", change)
    assert not ok and "changed again" in said and not sent, said
