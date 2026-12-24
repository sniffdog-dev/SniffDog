"""`sniffdog try` puts back only what its command left, itself and through the timer in the cluster."""

import copy
import json

from kubernetes.client.exceptions import ApiException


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


def test_a_change_of_a_teammate_is_not_undone_from_a_kept_copy_without_the_add_on(monkeypatch):
    """An undo writes what a record says. One that came over the team is shown to a person first, and only the add-on does that."""
    from sniffdog import addons, try_cli

    monkeypatch.setattr(addons, "team", lambda: None)
    record = {"id": "ch_abcdef", "namespace": "shop", "proof": "", "changes": []}
    ok, (why,) = try_cli.undo_all(record, [], None, force=True)
    assert not ok and "made on a teammate's machine: undo it there" in why and "sniffdog team install" in why


def test_the_help_of_undo_says_once_what_happens_without_an_id(monkeypatch):
    from typer.testing import CliRunner

    from sniffdog import cli, try_cli

    def said():
        return " ".join(CliRunner().invoke(cli.app, ["try", "undo", "--help"]).output.split())

    assert "Left out, ID is your change on a timer" in said()
    monkeypatch.setattr(try_cli.undo_cmd, "__doc__", "Undo a change.\n\nLeft out, ID offers everything.")
    assert said().count("Left out") == 1 and "offers everything" in said()
