"""What a command will touch is asked before it runs, without running it: so that nothing it changes is passed over in silence."""

import json
import subprocess

import pytest

from backend.harness import kube, reach
from backend.harness import undo as U

K = "kubectl"


class Api:
    """The little of an API server that is read here."""

    RESOURCES = {"v1": [("configmaps", "ConfigMap", True), ("services", "Service", True), ("secrets", "Secret", True),
                        ("namespaces", "Namespace", False), ("nodes", "Node", False), ("persistentvolumeclaims", "PersistentVolumeClaim", True)],
                 "apps/v1": [("deployments", "Deployment", True), ("deployments/scale", "Scale", True)],
                 "networking.k8s.io/v1": [("ingresses", "Ingress", True)]}

    def __init__(self, *objects):
        self.objects = {self.path(o): o for o in objects}
        self.asked = []

    def path(self, o):
        plural = next(p for p, k, _ in self.RESOURCES[o["apiVersion"]] if k == o["kind"])
        return reach._path(o["apiVersion"], plural, o["metadata"].get("namespace", ""), o["metadata"]["name"])

    def get_json(self, api, path, **kw):
        self.asked.append(path)
        version = path.removeprefix("/apis/").removeprefix("/api/")
        if version in self.RESOURCES:
            return {"resources": [{"name": n, "kind": k, "namespaced": s} for n, k, s in self.RESOURCES[version]]}
        if path in self.objects:
            return self.objects[path]
        if any(path == p.rsplit("/", 1)[0] for p in self.objects):
            return {"items": [o for p, o in self.objects.items() if p.rsplit("/", 1)[0] == path]}
        raise kube.ApiError(404, "not found", {})


def obj(kind, name, ns="shop", version="v1", **more):
    return {"apiVersion": version, "kind": kind, "metadata": {"name": name, **({"namespace": ns} if ns else {})}, **more}


DEPLOY = obj("Deployment", "web", version="apps/v1", spec={"replicas": 1})
INGRESS = obj("Ingress", "web", version="networking.k8s.io/v1", spec={"rules": []})


@pytest.fixture
def world(monkeypatch):
    class World:
        api = Api(DEPLOY, INGRESS)
        ran: list = []
        answers: list = []

        def run(self, argv, **kw):
            self.ran.append((argv, kw))
            code, out = self.answers.pop(0) if self.answers else (1, "")
            return subprocess.CompletedProcess(argv, code, out.encode(), b"")

        def ask(self, *argv, says=(), stdin=None, code=0):
            self.ran, self.answers = [], [(code, "\n".join(json.dumps(o) for o in says))]
            return reach.foresee([K, *argv], {}, U.Clients(apps=None, core=None, api=object()), "default", stdin, self.run)

    w = World()
    monkeypatch.setattr(kube, "get_json", lambda *a, **k: w.api.get_json(*a, **k))
    return w


def asked(w):
    return [" ".join(a) for a, _ in w.ran]


@pytest.mark.parametrize("argv", [
    "apply -f web.yaml", "apply -k overlays/prod", "-n shop patch deploy web -p {}", "label deploy/web a=b", "annotate svc web a=b",
    "set image deploy/web app=x:2", "set env deploy/web A=1", "scale deploy/web --replicas=3", "create -f x.yaml", "rollout undo deploy/web",
    "autoscale deploy web --max=3", "expose deploy web --port=80", "replace -f x.yaml", "taint nodes n1 a=b:NoSchedule"])
def test_kubectl_is_asked_with_a_dry_run_of_the_same_command(world, argv):
    r = world.ask(*argv.split(), says=[DEPLOY])
    assert asked(world) == [f"kubectl {argv} --dry-run=server -o json"] and r.known


def test_a_dry_run_comes_before_what_belongs_to_a_program_in_a_pod(world):
    world.ask("run", "x", "--image=y", "--", "sleep", "1", says=[DEPLOY])
    assert asked(world) == ["kubectl run x --image=y --dry-run=server -o json -- sleep 1"]


@pytest.mark.parametrize("given,asks", [
    ("apply -f x.yaml -o yaml", "apply -f x.yaml"), ("apply -f x.yaml --output=name", "apply -f x.yaml"),
    ("apply -f x.yaml -oyaml --force", "apply -f x.yaml"), ("apply -f x.yaml --dry-run=none", "apply -f x.yaml")])
def test_flags_that_do_not_go_with_a_dry_run_are_left_out_of_the_question(world, given, asks):
    world.ask(*given.split(), says=[DEPLOY])
    assert asked(world) == [f"kubectl {asks} --dry-run=server -o json"]


@pytest.mark.parametrize("given,asks", [
    ("delete deploy web -n shop --grace-period=0 --force", "get deploy web -n shop --ignore-not-found -o json"),
    ("delete deploy --all -n shop --wait=false", "get deploy -n shop --ignore-not-found -o json"),
    ("-n shop delete deploy -l app=web --timeout 5s", "get deploy -n shop -l app=web --ignore-not-found -o json"),
    ("edit deploy/web -nshop", "get deploy/web -n shop --ignore-not-found -o json"),
    ("rollout restart deploy/web", "get deploy/web --ignore-not-found -o json"),
    ("drain n1 --ignore-daemonsets", "get nodes n1 --ignore-not-found -o json"),
    ("delete -f x.yaml", "create -f x.yaml --dry-run=client --validate=false -o json"),
    ("replace --force -f x.yaml", "create -f x.yaml --dry-run=client --validate=false -o json"),
])
def test_what_has_no_dry_run_is_read_by_the_same_selection(world, given, asks):
    r = world.ask(*given.split(), says=[DEPLOY])
    assert asked(world) == [f"kubectl {asks}"]
    assert r.known and [t.changes for t in r.objects] == [True]


@pytest.mark.parametrize("argv", ["get pods", "logs web", "rollout status deploy/web", "config use-context x", "apply -f x --dry-run=client",
                                  "apply -f x --dry-run", "set image --local -f x a=b", "set env deploy/web --list", "auth can-i get pods"])
def test_a_command_that_only_reads_is_known_to(world, argv):
    r = world.ask(*argv.split())
    assert r.known and r.reads and not world.ran


@pytest.mark.parametrize("argv", ["exec web -- sh", "cp a web:/b", "argo rollouts promote web", "debug web", "certificate approve x",
                                  "apply set-last-applied -f x"])
def test_nothing_is_claimed_about_what_can_not_be_asked(world, argv):
    r = world.ask(*argv.split())
    assert not r.known and not r.objects and not world.ran


@pytest.mark.parametrize("argv", [["sh", "-c", "kubectl apply -f x"], ["helm", "upgrade", "x", "y"], ["./deploy.sh"], ["env", "A=1", K, "apply"]])
def test_other_programs_are_never_run_to_ask(world, argv):
    assert reach.foresee(argv, {}, None, "default", None, world.run) == reach.Reach() and not world.ran


def test_a_manifest_says_itself_where_it_works(world):
    r = world.ask("apply", "-f", "x.yaml", says=[{**DEPLOY, "spec": {"replicas": 5}}])
    assert r.namespaces() == ["shop"]


def test_what_a_command_leaves_as_it_is_does_not_count(world):
    r = world.ask("apply", "-f", "x.yaml", says=[{"kind": "List", "apiVersion": "v1", "items": [
        DEPLOY, {**INGRESS, "spec": {"rules": [1]}}, obj("ConfigMap", "new", "web"), obj("Namespace", "web", "")]}])
    assert [(t.ref, t.changes) for t in r.objects] == [("deployment/web", False), ("ingress/web", True), ("configmap/new", True),
                                                      ("namespace/web", True)]
    assert r.namespaces() == ["web"] and [t.ref for t in r.uncovered()] == ["ingress/web", "namespace/web"]


def test_scale_answers_with_the_object_as_it_is_and_still_changes_it(world):
    assert [t.changes for t in world.ask("scale", "deploy/web", "--replicas=3", says=[DEPLOY]).objects] == [True]


def test_a_cluster_that_has_no_dry_run_for_it_is_asked_what_the_files_name(world):
    world.ran, world.answers = [], [(1, ""), (0, json.dumps(DEPLOY))]
    r = reach.foresee([K, "apply", "-f", "x.yaml"], {}, U.Clients(apps=None, core=None, api=object()), "default", None, world.run)
    assert [a.split()[4] for a in asked(world)] == ["--dry-run=server", "--dry-run=client"]
    assert r.known and r.namespaces() == ["shop"] and r.objects[0].changes is None


def test_what_the_files_name_is_also_learned_for_a_server_side_apply(world):
    world.ran, world.answers = [], [(1, ""), (0, json.dumps(DEPLOY))]
    r = reach.foresee([K, "apply", "--server-side", "--force-conflicts", "-f", "x.yaml"], {}, U.Clients(apps=None, core=None, api=object()),
                      "default", None, world.run)
    assert asked(world) == ["kubectl apply --server-side --force-conflicts -f x.yaml --dry-run=server -o json",
                            "kubectl apply -f x.yaml --dry-run=client -o json"] and r.namespaces() == ["shop"]


def test_a_command_that_also_deletes_what_is_not_named_says_so(world):
    assert world.ask("apply", "--prune", "-l", "app=x", "-f", "x", says=[DEPLOY]).more
    assert not world.ask("apply", "-f", "x", says=[DEPLOY]).more


def test_a_question_that_fails_claims_nothing(world):
    assert not world.ask("apply", "-f", "x.yaml", code=1).known

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 30)

    assert not reach.foresee([K, "apply", "-f", "x"], {}, None, "default", None, slow).known


@pytest.mark.parametrize("argv,reads", [
    ("apply -f -", True), ("apply -f- -n shop", True), ("create --filename=-", True), ("apply --filename -", True), ("apply -f x.yaml", False),
    ("exec -i web -- tee -f -", False), ("patch deploy web -p -", False)])
def test_what_is_piped_in_is_noticed(argv, reads):
    assert reach.reads_stdin([K, *argv.split()]) is reads


def test_what_is_piped_in_is_given_to_the_question(world):
    world.ask("apply", "-f", "-", says=[DEPLOY], stdin=b"kind: X")
    assert world.ran[0][1]["input"] == b"kind: X"
    world.ask("apply", "-f", "x", says=[DEPLOY])
    assert world.ran[0][1]["stdin"] == subprocess.DEVNULL


def test_a_secret_is_never_read_to_name_it(world):
    r = world.ask("-n", "shop", "delete", "secret", "db")
    assert not world.ran and [t.ref for t in r.uncovered()] == ["secret/db"] and not any("secrets" in p for p in world.api.asked)
    r = world.ask("delete", "cm,secret", "-l", "app=x", says=[obj("ConfigMap", "c")])
    assert asked(world) == ["kubectl get cm -l app=x --ignore-not-found -o json"]
    assert [t.ref for t in r.objects] == ["secrets", "configmap/c"]
    r = world.ask("apply", "-f", "x", says=[obj("Secret", "db", data={"p": "eA=="})])
    assert not any("secrets" in p for p in world.api.asked)
    assert reach.became(U.Clients(apps=None, core=None, api=object()), r, "shop") == ["secret/db (Secrets are not looked at)"]


def test_afterwards_it_is_said_what_became_of_what_can_not_be_put_back(world):
    r = world.ask("apply", "-f", "x", says=[{**INGRESS, "spec": {"rules": [1]}}, obj("Namespace", "new", ""), {**DEPLOY, "spec": {}}])
    clients = U.Clients(apps=None, core=None, api=object())
    assert reach.became(clients, r, "shop") == []  # it failed: nothing was changed
    world.api.objects[world.api.path(INGRESS)] = {**INGRESS, "spec": {"rules": [1]}, "status": {"x": 1}}
    new = obj("Namespace", "new", "")
    world.api.objects[world.api.path(new)] = new
    assert reach.became(clients, r, "shop") == ["ingress/web changed", "namespace/new created"]


def test_without_an_answer_the_usual_kinds_are_compared(world):
    clients = U.Clients(apps=None, core=None, api=object())
    before = reach.survey(clients, "shop")
    assert set(before) == {"ingress/web"} and not any("secrets" in p for p in world.api.asked)
    pvc = obj("PersistentVolumeClaim", "data")
    world.api.objects = {world.api.path(pvc): pvc}
    assert reach.moved(before, reach.survey(clients, "shop")) == ["ingress/web deleted", "persistentvolumeclaim/data created"]
