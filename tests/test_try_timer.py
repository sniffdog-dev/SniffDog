"""The timer `sniffdog try` leaves in the cluster, run step by step against a stand-in API server: with nobody else
editing it restores exactly, and once somebody has edited the object it holds back and says so."""

import copy
import json
import re

import pytest
from kubernetes.client.exceptions import ApiException

from backend.harness import kube
from backend.harness import undo as U

NS = "shop"
REVISION = "deployment.kubernetes.io/revision"


class Refused(Exception):
    """A request the server turns down, as kubectl would report it."""


class Server:
    """Objects by (plural, name), with versions. Behaves as a real cluster was seen to: `rollout undo` puts the old
    revision's annotations back over the Deployment's, `replace` overwrites the whole object unless it names a version
    that is no longer current, and a JSON patch test treats a missing path as null."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}
        self.history: dict[tuple[str, int], tuple[dict, dict]] = {}  # (deployment, revision) -> template, annotations
        self.version = 10
        self.taken: set[str] = set()  # addresses that were given to somebody else

    def put(self, plural, obj):
        self.version += 1
        obj = copy.deepcopy(obj)
        meta = obj.setdefault("metadata", {})
        old = self.objects.get((plural, meta["name"]))
        # an object made again under the same name is another object
        meta["uid"] = (old or {}).get("metadata", {}).get("uid") or f"uid-{meta['name']}-{self.version}"
        meta["resourceVersion"] = str(self.version)
        meta["namespace"] = NS
        if plural in ("deployments", "statefulsets", "daemonsets"):
            changed = old is None or old["spec"] != obj["spec"] \
                or old["metadata"].get("annotations") != meta.get("annotations")
            meta["generation"] = (old["metadata"]["generation"] if old else 0) + (1 if changed else 0)
        if plural == "deployments":
            self._number(obj, old)
        self.objects[(plural, meta["name"])] = obj
        return obj

    def _number(self, obj, old):
        """What the controller does: a new pod template gets the next revision."""
        name = obj["metadata"]["name"]
        notes = obj["metadata"].setdefault("annotations", {})
        if old is None or old["spec"]["template"] != obj["spec"]["template"]:
            known = [r for n, r in self.history if n == name]
            same = [r for n, r in self.history if n == name and self.history[(n, r)][0] == obj["spec"]["template"]]
            for r in same:
                del self.history[(name, r)]
            notes[REVISION] = str(max(known, default=0) + 1)
        self.history[(name, int(notes[REVISION]))] = (copy.deepcopy(obj["spec"]["template"]), dict(notes))

    def get(self, plural, name):
        found = self.objects.get((plural, name))
        if found is None:
            raise kube.ApiError(404, "not found", {})
        return copy.deepcopy(found)

    def edit(self, plural, name, change):
        obj = self.get(plural, name)
        change(obj)
        self.put(plural, obj)

    # ── the kubectl commands the timer runs ──

    def kubectl(self, args, files):
        verb = args[0]
        if verb == "rollout":
            name = args[2].split("/", 1)[1]
            revision = int(next(a for a in args if a.startswith("--to-revision=")).split("=")[1])
            template, notes = self.history[(name, revision)]
            obj = self.get("deployments", name)
            obj["spec"]["template"] = copy.deepcopy(template)
            obj["metadata"]["annotations"] = dict(notes)
            self.put("deployments", obj)
        elif verb == "scale":
            name = args[1].split("/", 1)[1]
            obj = self.get("deployments", name)
            flags = dict(a[2:].split("=") for a in args if a.startswith("--") and "=" in a)
            if "current-replicas" in flags and int(flags["current-replicas"]) != obj["spec"]["replicas"]:
                raise Refused("current replicas do not match")
            obj["spec"]["replicas"] = int(flags["replicas"])
            self.put("deployments", obj)
        elif verb in ("replace", "create"):
            body = json.loads(files[args[2].rsplit("/", 1)[-1]])
            plural, name = body["kind"].lower() + "s", body["metadata"]["name"]
            current = self.objects.get((plural, name))
            if verb == "create" and current is not None:
                raise Refused("already exists")
            wanted = body["metadata"].get("resourceVersion")
            if verb == "replace" and wanted and wanted != current["metadata"]["resourceVersion"]:
                raise Refused("the object has been modified")
            if current is not None and wanted and U.editable(current) == U.editable(body):
                return  # nothing to change: the server keeps the version
            self.put(plural, body)
        elif verb == "delete":
            plural = "deployments" if args[1] == "deployment" else args[1]
            self.objects.pop((plural, args[2]), None)
        elif verb == "patch":
            plural = "deployments" if args[1] == "deployment" else args[1]
            obj = self.get(plural, args[2])
            text = (args[args.index("-p") + 1] if "-p" in args
                    else files[args[args.index("--patch-file") + 1].rsplit("/", 1)[-1]])
            written = False
            for op in json.loads(text):  # all or nothing, as the server applies it
                *path, last = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].strip("/").split("/")]
                node = obj
                for part in path:
                    if not isinstance(node.get(part), dict):
                        raise Refused(f"no such path {op['path']}")
                    node = node[part]
                if op["op"] == "add" or op["op"] == "replace" and last in node:
                    node[last] = op["value"]
                    written = True
                elif op["op"] == "remove" and last in node:
                    del node[last]
                    written = True
                elif op["op"] != "test" or node.get(last) != op["value"]:
                    raise Refused(f"test failed at {op['path']}")
            if written:
                self.put(plural, obj)
        else:
            raise AssertionError(f"the timer ran something unexpected: {args}")

    # ── the client the product reads and writes through ──

    def get_json(self, api, path):
        found = re.fullmatch(r"/(?:api/v1|apis/[^/]+/[^/]+)/namespaces/[^/]+/([a-z]+)(?:/([^/]+))?", path)
        plural, name = found.group(1), found.group(2)
        if name:
            return self.get(plural, name)
        return {"items": [copy.deepcopy(o) for (p, _), o in self.objects.items() if p == plural]}

    def request(self, api, method, path, body=None, **kw):
        found = re.fullmatch(r".*/namespaces/[^/]+/([a-z]+)(?:/([^/]+))?", path)
        plural, name = found.group(1), found.group(2)
        if method == "DELETE":
            self.objects.pop((plural, name), None)
        elif method == "PUT":
            if body["metadata"].get("resourceVersion") != self.get(plural, name)["metadata"]["resourceVersion"]:
                return 409, b'{"message": "conflict"}'
            self.put(plural, body)
        elif (body.get("spec") or {}).get("clusterIP") in self.taken:
            return 422, json.dumps({"message": 'Service "web" is invalid: spec.clusterIPs: Invalid value: ["10.0.0.7"]: failed to '
                                               "allocate IP 10.0.0.7: provided IP is already allocated"}).encode()
        else:
            self.put(plural, body)
        return 200, {}

    # the Deployment calls
    def read_namespaced_deployment(self, name, ns):
        return self.get("deployments", name)

    def list_namespaced_deployment(self, ns):
        return {"items": [copy.deepcopy(o) for (p, _), o in self.objects.items() if p == "deployments"]}

    def replace_namespaced_deployment(self, name, ns, body):
        self.put("deployments", body)

    def create_namespaced_deployment(self, ns, body):
        if ("deployments", body["metadata"]["name"]) in self.objects:
            raise kube.ApiError(409, "already exists", {})
        self.put("deployments", body)

    def delete_namespaced_deployment(self, name, ns, propagation_policy=None):
        self.objects.pop(("deployments", name), None)


class Made:
    """The cluster's side of a timer: Jobs, CronJobs, Roles and the rest, with uids and owners. What nobody owns any more goes, as
    the garbage collector does it. ``refuse(verb, kind, name)`` may answer (status, message)."""

    VERB = re.compile(r"(create|read|list|patch|delete)_namespaced_(\w+)")

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict] = {}
        self.refuse = lambda verb, kind, name: None
        self.asked: list[tuple[str, str, str]] = []
        self.serial = 0

    @property
    def objects(self):
        """What the timer created and is still there."""
        return [(f"create_namespaced_{kind}", o) for (kind, _), o in self.store.items() if kind not in ("pod", "event")]

    def names(self, kind):
        return [n for k, n in self.store if k == kind]

    def __getattr__(self, call):
        found = self.VERB.fullmatch(call)
        if not found:
            raise AttributeError(call)
        verb, kind = found.groups()

        def do(*args, label_selector="", field_selector="", **kw):
            body = args[-1] if verb in ("create", "patch") else None
            name = body["metadata"]["name"] if verb == "create" else "" if verb == "list" else args[0]
            self.asked.append((verb, kind, name))
            if no := self.refuse(verb, kind, name):
                raise ApiException(status=no[0], http_resp=_Answer(*no))
            return getattr(self, f"_{verb}")(kind, name, body, label_selector, field_selector)

        return do

    def _create(self, kind, name, body, *_):
        self.serial += 1
        if (kind, name) in self.store:
            raise ApiException(status=409, http_resp=_Answer(409, "already exists"))
        self.store[(kind, name)] = body = copy.deepcopy(body)
        body["metadata"].update(uid=f"{kind}-{self.serial}", creationTimestamp="2026-12-24T10:00:00Z")
        return copy.deepcopy(body)

    def _read(self, kind, name, *_):
        if (kind, name) not in self.store:
            raise ApiException(status=404, http_resp=_Answer(404, "not found"))
        return copy.deepcopy(self.store[(kind, name)])

    def _list(self, kind, name, body, labels, fields):
        return {"items": [copy.deepcopy(o) for (k, _), o in self.store.items() if k == kind and _fits(o, labels)]}

    def _patch(self, kind, name, body, *_):
        self._read(kind, name)
        merge(self.store[(kind, name)], body)
        return self._read(kind, name)

    def _delete(self, kind, name, *_):
        self._read(kind, name)
        del self.store[(kind, name)]
        self.collect()
        return {}

    def collect(self):
        while True:
            uids = {o["metadata"]["uid"] for o in self.store.values()}
            gone = [k for k, o in self.store.items() if (own := o["metadata"].get("ownerReferences"))
                    and not any(r["uid"] in uids for r in own)]
            if not gone:
                return
            for k in gone:
                del self.store[k]

    # what the controllers and nodes do

    def start(self, cronjob, late=False):
        """The CronJob's time has come: it makes a Job. ``late``: its controller has not heard yet that it is switched off."""
        cron = self.store[("cron_job", cronjob)]
        assert late or not cron["spec"].get("suspend"), f"{cronjob} is suspended"
        self._create("job", f"{cronjob}-1", {"metadata": {
            "name": f"{cronjob}-1", "labels": cron["spec"]["jobTemplate"]["metadata"]["labels"],
            "ownerReferences": [{"kind": "CronJob", "name": cronjob, "uid": cron["metadata"]["uid"]}]}, "status": {"active": 1}})

    def end(self, cronjob, ok):
        if job := self.store.get(("job", f"{cronjob}-1")):
            job["status"] = {"conditions": [{"type": "Complete" if ok else "Failed", "status": "True"}]}

    def rehearse(self, **status):
        """What became of the rehearsal: ``succeeded=1``, or ``state=`` of its container with ``failed=True`` when it is over."""
        (name,) = [n for n in self.names("job") if n.endswith("-check")]
        job = self.store[("job", name)]
        state, failed = status.pop("state", None), status.pop("failed", False)
        job["status"] = status or ({"conditions": [{"type": "Failed", "status": "True"}]} if failed else {"active": 1})
        if state:
            self.store[("pod", name)] = {"metadata": {"name": name, "uid": "pod", "labels": job["spec"]["template"]["metadata"]["labels"]},
                                         "status": {"initContainerStatuses": [{"image": "registry.k8s.io/kubectl:v1.30.0", "state": state}]}}


class _Text(str):
    def decode(self, *args):
        return str(self)


class _Answer:
    """What the client library is given: older releases of it take the text as it is, newer ones decode it."""

    def __init__(self, status, message):
        self.status, self.reason = status, {403: "Forbidden", 404: "Not Found"}.get(status, "")
        self.data = _Text(json.dumps({"message": message}))
        self.headers: dict = {}

    def getheaders(self):
        return {}


def _fits(obj, selector):
    labels = obj["metadata"].get("labels") or {}
    for part in filter(None, selector.split(",")):
        key, eq, value = part.partition("=")
        if labels.get(key) != value if eq else (key.lstrip("!") in labels) == key.startswith("!"):
            return False
    return True


def merge(into, patch):
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            merge(into[k], v)
        else:
            into[k] = copy.deepcopy(v)


def essence(server):
    """What a person could see of every object, without what the server keeps for itself."""
    out = {}
    for key, obj in server.objects.items():
        meta = {k: v for k, v in obj["metadata"].items() if k not in ("resourceVersion", "generation")}
        meta["annotations"] = {k: v for k, v in (meta.get("annotations") or {}).items() if k != REVISION}
        out[key] = {**obj, "metadata": meta}
    return out


def meta(name, **kw):
    return {"name": name, **kw}


def deployment(image="web:1", replicas=1):
    return {"kind": "Deployment", "metadata": meta("web"),
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": "web"}},
                     "template": {"metadata": {"labels": {"app": "web"}},
                                  "spec": {"containers": [{"name": "app", "image": image}]}}}}


def configmap(data=None, **kw):
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta("cfg"), **({"data": data} if data else {}), **kw}


def service(app="web"):
    return {"apiVersion": "v1", "kind": "Service", "metadata": meta("web"),
            "spec": {"clusterIP": "10.0.0.7", "selector": {"app": app}, "ports": [{"port": 80, "targetPort": 8080}]}}


def statefulset(image="db:1", **kw):
    return {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": meta("db", **kw),
            "spec": {"replicas": 1, "serviceName": "db", "template": {
                "metadata": {"creationTimestamp": None, "labels": {"app": "db"}},
                "spec": {"containers": [{"name": "db", "image": image}]}}}}


class World:
    def __init__(self, monkeypatch, *objects):
        self.server = Server()
        for plural, obj in objects:
            self.server.put(plural, obj)
        monkeypatch.setattr(kube, "get_json", self.server.get_json)
        monkeypatch.setattr(kube, "request", self.server.request)
        self.made = Made()
        self.clients = U.Clients(apps=self.server, core=self.made, batch=self.made, rbac=self.made,
                                 version=lambda: "v1.30.0", api=object())

    def read(self):
        return (U.snapshot(U.list_deployments(self.clients, NS)), U.snapshot_others(self.clients, NS))

    def run(self, command):
        """What `try` does around a command: snapshot, run, compare."""
        before, others = self.read()
        command(self.server)
        after, others_after = self.read()
        return U.diff(before, after) + U.diff_others(others, others_after)

    def arm(self, changes):
        return U.arm_cluster_timer(self.clients, "ch_abcd12", NS, changes, 2_000_000_000, "kubectl ...")

    def fire(self):
        """Run every CronJob's steps in order, as the cluster would: a step that fails stops that job."""
        return [why for name in self.made.names("cron_job") if (why := self.fire_one(name))]

    def fire_one(self, name, steps=99):
        """Its time has come. ``steps``: how many of them run before the pod is lost."""
        made = self.made
        if ("job", f"{name}-1") not in made.store:
            made.start(name)
        spec = made.store[("cron_job", name)]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        files = {}
        for vol in spec.get("volumes") or []:
            files.update(made.store[("secret", vol["secret"]["secretName"])]["stringData"] if "secret" in vol
                         else made.store[("config_map", vol["configMap"]["name"])]["data"])
        for step in [*spec["initContainers"], *spec["containers"]][:steps]:
            if "-f" in step["args"] or "--patch-file" in step["args"]:
                assert step.get("volumeMounts"), "the step reads a file that is not mounted"
            if step["args"][:2] == ["delete", "cronjob"]:
                made._delete("cron_job", step["args"][2])
                continue
            try:
                self.server.kubectl(step["args"], files)
            except Refused as exc:
                made.end(name, False)
                return str(exc)
        if steps == 99:
            made.end(name, True)
        return ""


def set_image(image):
    return lambda s: s.edit("deployments", "web",
                            lambda o: o["spec"]["template"]["spec"]["containers"][0].update(image=image))


def set_data(**data):
    return lambda s: s.edit("configmaps", "cfg", lambda o: o.setdefault("data", {}).update(data))


def note(plural, name, field="annotations"):
    return lambda s: s.edit(plural, name, lambda o: o["metadata"].setdefault(field, {}).update(owner="them"))


def select(app):
    return lambda s: s.edit("services", "web", lambda o: o["spec"].update(selector={"app": app}))


def scale(n):
    return lambda s: s.edit("deployments", "web", lambda o: o["spec"].update(replicas=n))


def sts_image(image):
    return lambda s: s.edit("statefulsets", "db",
                            lambda o: o["spec"]["template"]["spec"]["containers"][0].update(image=image))


def both(s):
    set_image("web:2")(s)
    scale(3)(s)


DEP = ("deployments", deployment())
CM = ("configmaps", configmap({"MODE": "a", "OTHER": "o"}))
ONLY = ("configmaps", configmap({"ONLY": "1"}))
SVC = ("services", service())

# ── nobody else edits: it restores ───────────────────────────────────────────

NO_EDIT = {
    "image": ([DEP], set_image("web:2")),
    "scale": ([DEP], scale(3)),
    "image and replicas": ([DEP], both),
    "configmap": ([CM], set_data(MODE="b", NEW="n")),
    "configmap only key removed": ([ONLY], lambda s: s.edit("configmaps", "cfg", lambda o: o.pop("data"))),
    "configmap annotation": ([CM], note("configmaps", "cfg")),
    "service": ([SVC], select("other")),
    "statefulset": ([("statefulsets", statefulset(labels={"a": "b"}, annotations={"c": "d"}))], sts_image("db:2")),
    "statefulset without labels or annotations": ([("statefulsets", statefulset())], sts_image("db:2")),
    "created configmap": ([], lambda s: s.put("configmaps", configmap({"MODE": "b"}))),
    "deleted configmap": ([CM], lambda s: s.objects.pop(("configmaps", "cfg"))),
    "deleted service": ([SVC], lambda s: s.objects.pop(("services", "web"))),
    "a load balancer writes the service status afterwards": ([SVC], select("other")),
}


def _status(s):
    s.edit("services", "web", lambda o: o.update(status={"loadBalancer": {"ingress": [{"ip": "203.0.113.9"}]}}))


def _without_server_ids(state):
    return {k: {**v, "metadata": {a: b for a, b in v["metadata"].items() if a != "uid"}, "status": None}
            for k, v in state.items()}


@pytest.mark.parametrize("case", list(NO_EDIT))
def test_with_nobody_else_editing_the_timer_restores(monkeypatch, case):
    objects, command = NO_EDIT[case]
    world = World(monkeypatch, *objects)
    start = essence(world.server)
    changes = world.run(command)
    if not changes:
        pytest.skip("`try` does not see this as a change")
    armed, why, _ = world.arm(changes)
    assert armed, why
    if case.startswith("a load balancer"):
        _status(world.server)
    assert world.fire() == []
    assert _without_server_ids(essence(world.server)) == _without_server_ids(start)


# ── somebody edits afterwards: it holds back ─────────────────────────────────

EDITED = {
    "configmap, a new key after the only one was removed": (
        [ONLY], lambda s: s.edit("configmaps", "cfg", lambda o: o.pop("data")), set_data(THEIRS="1")),
    "configmap, another key": ([CM], set_data(MODE="b"), set_data(OTHER="theirs")),
    "configmap, a label": ([CM], set_data(MODE="b"), note("configmaps", "cfg", "labels")),
    "configmap, an annotation": ([CM], set_data(MODE="b"), note("configmaps", "cfg")),
    "configmap, binaryData": ([CM], set_data(MODE="b"), lambda s: s.edit(
        "configmaps", "cfg", lambda o: o.update(binaryData={"THEIRS": "aGVsbG8="}))),
    "service, a label": ([SVC], select("other"), note("services", "web", "labels")),
    "service, an annotation": ([SVC], select("other"), note("services", "web")),
    "service, the selector": ([SVC], select("other"), select("theirs")),
    "deployment, the image": ([DEP], set_image("web:2"), set_image("theirs:9")),
    "deployment, the replicas it scaled": ([DEP], scale(3), scale(4)),
    "statefulset, an annotation where there was none": (
        [("statefulsets", statefulset())], sts_image("db:2"), note("statefulsets", "db")),
    "statefulset, a label": ([("statefulsets", statefulset(labels={"a": "b"}))], sts_image("db:2"),
                             note("statefulsets", "db", "labels")),
    "created configmap, edited": ([], lambda s: s.put("configmaps", configmap({"MODE": "b"})), set_data(MODE="c")),
    "created deployment, edited": ([], lambda s: s.put("deployments", deployment()), note("deployments", "web")),
    "created deployment, a finalizer": ([], lambda s: s.put("deployments", deployment()), lambda s: s.edit(
        "deployments", "web", lambda o: o["metadata"].update(finalizers=["example.com/keep"]))),
    "deleted configmap, made again by somebody": (
        [CM], lambda s: s.objects.pop(("configmaps", "cfg")), lambda s: s.put("configmaps", configmap({"MODE": "z"}))),
    "service, a finalizer": ([SVC], select("other"), lambda s: s.edit(
        "services", "web", lambda o: o["metadata"].update(finalizers=["example.com/keep"]))),
    "configmap, an owner": ([CM], set_data(MODE="b"), lambda s: s.edit(
        "configmaps", "cfg", lambda o: o["metadata"].update(ownerReferences=[{"name": "theirs"}]))),
}


@pytest.mark.parametrize("case", list(EDITED))
def test_after_somebody_edits_the_timer_holds_back(monkeypatch, case):
    objects, command, edit = EDITED[case]
    world = World(monkeypatch, *objects)
    changes = world.run(command)
    armed, why, _ = world.arm(changes)
    assert armed, why
    edit(world.server)
    theirs = essence(world.server)
    world.fire()
    assert essence(world.server) == theirs


@pytest.mark.parametrize("where", ["labels", "annotations"])
def test_a_note_on_a_deployment_is_kept_while_the_image_is_restored(monkeypatch, where):
    world = World(monkeypatch, DEP)
    changes = world.run(set_image("web:2"))
    assert world.arm(changes)[0]
    note("deployments", "web", where)(world.server)
    assert world.fire() == []
    now = world.server.get("deployments", "web")
    assert now["spec"]["template"]["spec"]["containers"][0]["image"] == "web:1"
    assert now["metadata"][where]["owner"] == "them"


@pytest.mark.parametrize("edit", [set_data(MODE="theirs"), note("configmaps", "cfg")], ids=["data", "annotation"])
def test_an_edit_made_before_the_timer_could_be_armed_leaves_it_unarmed(monkeypatch, edit):
    world = World(monkeypatch, CM)
    changes = world.run(set_data(MODE="b"))
    edit(world.server)
    armed, why, made = world.arm(changes)
    assert not armed and "edited" in why and not world.made.objects, why


def test_a_timer_that_cannot_check_is_not_armed(monkeypatch):
    world = World(monkeypatch, CM)
    changes = world.run(set_data(MODE="b"))

    def unreadable(api, path):
        raise kube.ApiError(403, "forbidden", {})

    monkeypatch.setattr(kube, "get_json", unreadable)
    armed, why, _ = world.arm(changes)
    assert not armed and why and not world.made.objects, why


# ── `sniffdog try undo` ──────────────────────────────────────────────────────

def test_try_undo_does_not_write_over_an_object_somebody_made_again(monkeypatch):
    world = World(monkeypatch, CM)
    (change,) = _kept(world.run(lambda s: s.objects.pop(("configmaps", "cfg"))))
    world.server.put("configmaps", configmap({"MODE": "theirs"}))
    ok, said = U.undo_change(world.clients, NS, change)
    assert not ok and "made again" in said, said
    assert world.server.get("configmaps", "cfg")["data"] == {"MODE": "theirs"}


def test_try_undo_does_not_call_somebody_elses_deployment_the_restored_one(monkeypatch):
    world = World(monkeypatch, DEP)
    (change,) = _kept(world.run(lambda s: s.objects.pop(("deployments", "web"))))
    world.server.put("deployments", deployment("theirs:9"))
    ok, said = U.undo_change(world.clients, NS, change)
    assert not ok and "made again" in said, said
    assert world.server.get("deployments", "web")["spec"]["template"]["spec"]["containers"][0]["image"] == "theirs:9"
    world.server.objects.pop(("deployments", "web"))
    assert U.undo_change(world.clients, NS, change)[0]
    ok, said = U.undo_change(world.clients, NS, change)
    assert ok and "already back" in said, said


def test_try_undo_says_an_annotated_object_was_edited_and_keeps_the_timer(monkeypatch):
    from typer.testing import CliRunner

    from sniffdog import cli, try_cli

    world = World(monkeypatch, CM)
    changes = world.run(set_data(MODE="b"))
    note("configmaps", "cfg")(world.server)
    rec = {"id": "ch_abcd12", "status": U.ARMED, "deadline": 2_000_000_000, "namespace": NS,
           "changes": [c.to_dict() for c in changes], "cluster_timer": {"armed": True}}
    finished = []
    monkeypatch.setattr(try_cli, "_pick", lambda *a, **k: rec)
    monkeypatch.setattr(try_cli, "_connect_to", lambda *a, **k: world.clients)
    monkeypatch.setattr(try_cli, "_finish", lambda *a: finished.append(a))
    out = CliRunner().invoke(cli.app, ["try", "undo", "ch_abcd12"])
    assert out.exit_code == 1 and "--force" in out.output and not finished, out.output
    assert world.server.get("configmaps", "cfg")["data"]["MODE"] == "b"


def _kept(changes):
    return [U.Change.from_dict(json.loads(json.dumps(c.to_dict()))) for c in changes]  # as the record holds it


@pytest.mark.parametrize("objects,command,edit", [
    ([CM], set_data(MODE="b"), note("configmaps", "cfg")),
    ([SVC], select("other"), note("services", "web")),
    ([SVC], select("other"), note("services", "web", "labels")),
    ([ONLY], lambda s: s.edit("configmaps", "cfg", lambda o: o.pop("data")), set_data(THEIRS="1")),
], ids=["configmap annotation", "service annotation", "service label", "only key removed"])
def test_try_undo_holds_back_from_any_edit_until_forced(monkeypatch, objects, command, edit):
    world = World(monkeypatch, *objects)
    start = essence(world.server)
    (change,) = _kept(world.run(command))
    edit(world.server)
    theirs = essence(world.server)
    ok, said = U.undo_change(world.clients, NS, change)
    assert not ok and "edited" in said and essence(world.server) == theirs, said
    assert said.count("--force") <= 1
    ok, said = U.undo_change(world.clients, NS, change, force=True)
    assert ok and essence(world.server) == start, said


@pytest.mark.parametrize("case", [c for c in NO_EDIT if c != "configmap annotation"])
def test_try_undo_restores_when_nobody_else_edited(monkeypatch, case):
    objects, command = NO_EDIT[case]
    world = World(monkeypatch, *objects)
    start = essence(world.server)
    for change in reversed(_kept(world.run(command))):
        ok, said = U.undo_change(world.clients, NS, change)
        assert ok, said
    assert _without_server_ids(essence(world.server)) == _without_server_ids(start)


def test_a_record_that_cannot_say_what_the_command_left_is_not_restored_blind(monkeypatch):
    world = World(monkeypatch, CM)
    (change,) = _kept(world.run(set_data(MODE="b")))
    old = U.Change.from_dict({k: v for k, v in change.to_dict().items() if k != "after_state"})
    ok, said = U.undo_change(world.clients, NS, old)
    assert not ok and "older version" in said and world.server.get("configmaps", "cfg")["data"]["MODE"] == "b", said
    assert U.undo_change(world.clients, NS, old, force=True)[0]


# ── what the person is told ──────────────────────────────────────────────────

@pytest.mark.parametrize("objects,command,edit,words", [
    ([CM], set_data(MODE="b"), set_data(OTHER="theirs"), "edited"),
    ([DEP], set_image("web:2"), note("deployments", "web"), "edited"),
    ([CM], set_data(MODE="b"), None, "could not revert it"),
], ids=["configmap", "deployment annotation", "nobody edited"])
def test_a_timer_that_held_back_says_the_object_was_edited(monkeypatch, objects, command, edit, words):
    from sniffdog import try_cli

    world = World(monkeypatch, *objects)
    changes = world.run(command)
    if edit:
        edit(world.server)
    said = {}
    monkeypatch.setattr(U, "timer_fired", lambda *a: "failed")
    monkeypatch.setattr(U, "disarm", lambda *a, **k: [])
    monkeypatch.setattr(try_cli, "_finish",
                        lambda rec, status, reason, now: said.update(reason=reason) or rec)
    rec = {"id": "ch_abcd12", "status": U.ARMED, "deadline": 0, "namespace": NS,
           "changes": [c.to_dict() for c in changes], "cluster_timer": {"armed": True}}
    try_cli.reconcile(rec, lambda r: world.clients)
    assert words in said["reason"], said


def test_an_account_that_cannot_make_the_timers_configmap_is_told_before_anything_runs(monkeypatch):
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group, ns: resource not in ("configmaps", "secrets"))
    ok, why = U.may_arm(U.Clients(apps=None, core=None, api=object()), NS)
    assert ok is False and "configmaps" in why
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group, ns: resource != "configmaps")
    assert U.may_arm(U.Clients(apps=None, core=None, api=object()), NS) == (True, "")  # a Secret does
    monkeypatch.setattr(kube, "can_i", lambda api, verb, resource, group, ns: (verb, resource) != ("get", "jobs"))
    ok, why = U.may_arm(U.Clients(apps=None, core=None, api=object()), NS)
    assert ok is False and "get on jobs" in why  # it could be made there, but nobody could see whether its trial run worked


# ── made again under the same name: not the object the command changed ─────────

def remade(plural, name, **changes):
    """Somebody deletes the object and creates it again: the same as it was unless ``changes`` say otherwise."""
    def do(s):
        obj = s.get(plural, name)
        obj["metadata"].pop("uid")
        for path, value in changes.items():
            if path == "image":
                obj["spec"]["template"]["spec"]["containers"][0]["image"] = value
            else:
                obj["spec"][path] = value
        del s.objects[(plural, name)]
        s.put(plural, obj)
        s.objects[(plural, name)]["metadata"]["annotations"] = obj["metadata"].get("annotations", {})
    return do


REMADE = {
    "scale, remade with another image": ([DEP], scale(3), remade("deployments", "web", image="theirs:9")),
    "scale, remade with the old replica count": ([DEP], scale(3), remade("deployments", "web", replicas=1)),
    "scale, remade identical": ([DEP], scale(3), remade("deployments", "web")),
    "image, remade identical": ([DEP], set_image("web:2"), remade("deployments", "web")),
    "image and replicas, remade identical": ([DEP], both, remade("deployments", "web")),
    "created deployment, remade identical": (
        [], lambda s: s.put("deployments", deployment()), remade("deployments", "web")),
    "configmap, remade identical": ([CM], set_data(MODE="b"), remade("configmaps", "cfg")),
    "created configmap, remade identical": (
        [], lambda s: s.put("configmaps", configmap({"MODE": "b"})), remade("configmaps", "cfg")),
    "service, remade identical": ([SVC], select("other"), remade("services", "web")),
    "statefulset, remade identical": (
        [("statefulsets", statefulset())], sts_image("db:2"), remade("statefulsets", "db")),
}


def _remade(monkeypatch, case, arm=True):
    objects, command, again = REMADE[case]
    world = World(monkeypatch, *objects)
    changes = world.run(command)
    if arm:
        armed, why, _ = world.arm(changes)
        assert armed, why
    again(world.server)
    return world, changes, essence(world.server)


@pytest.mark.parametrize("case", list(REMADE))
def test_the_timer_leaves_an_object_that_was_made_again(monkeypatch, case):
    world, _, theirs = _remade(monkeypatch, case)
    assert world.fire(), "the job reported success"
    assert essence(world.server) == theirs


@pytest.mark.parametrize("case", list(REMADE))
def test_an_object_that_was_made_again_before_the_timer_was_armed_is_left_alone(monkeypatch, case):
    world, changes, theirs = _remade(monkeypatch, case, arm=False)
    world.arm(changes)
    world.fire()
    assert essence(world.server) == theirs


@pytest.mark.parametrize("case", list(REMADE))
def test_try_undo_leaves_an_object_that_was_made_again(monkeypatch, case):
    world, changes, theirs = _remade(monkeypatch, case, arm=False)
    for change in _kept(changes):
        ok, said = U.undo_change(world.clients, NS, change)
        assert not ok and "made again" in said, said
    assert essence(world.server) == theirs


@pytest.mark.parametrize("case", list(REMADE))
def test_an_object_that_was_made_again_is_never_reported_as_restored(monkeypatch, case):
    from sniffdog import try_cli

    world, changes, _ = _remade(monkeypatch, case, arm=False)
    said = {}
    monkeypatch.setattr(U, "timer_fired", lambda *a: "failed")
    monkeypatch.setattr(U, "disarm", lambda *a, **k: [])
    monkeypatch.setattr(try_cli, "_finish", lambda rec, status, reason, now: said.update(reason=reason) or rec)
    rec = {"id": "ch_abcd12", "status": U.ARMED, "deadline": 0, "namespace": NS,
           "changes": [c.to_dict() for c in changes], "cluster_timer": {"armed": True}}
    try_cli.reconcile(rec, lambda r: world.clients)
    assert rec["reverted"] is False and "made again" in said["reason"], said


def test_try_undo_says_careful_and_keeps_the_timer_when_the_object_was_made_again(monkeypatch):
    from typer.testing import CliRunner

    from sniffdog import cli, try_cli

    world, changes, theirs = _remade(monkeypatch, "scale, remade identical", arm=False)
    rec = {"id": "ch_abcd12", "status": U.ARMED, "deadline": 2_000_000_000, "namespace": NS,
           "changes": [c.to_dict() for c in changes], "cluster_timer": {"armed": True},
           "after_generation": {"web": world.server.get("deployments", "web")["metadata"]["generation"]}}
    finished = []
    monkeypatch.setattr(try_cli, "_pick", lambda *a, **k: rec)
    monkeypatch.setattr(try_cli, "_connect_to", lambda *a, **k: world.clients)
    monkeypatch.setattr(try_cli, "_finish", lambda *a: finished.append(a))
    out = CliRunner().invoke(cli.app, ["try", "undo", "ch_abcd12"])
    assert out.exit_code == 1 and "--force" in out.output and not finished, out.output
    assert essence(world.server) == theirs


def test_the_timer_does_not_restore_a_change_it_cannot_tie_to_an_object(monkeypatch):
    world = World(monkeypatch, DEP)
    changes = world.run(scale(3))
    changes[0].after_uid = ""
    armed, why, _ = world.arm(changes)
    assert not armed and not world.made.objects, why
