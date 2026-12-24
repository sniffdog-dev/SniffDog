"""`sniffdog try` on a real control plane, as companies run it: python tests/control_plane/check_try.py [version] [scene ...]

Strict security levels, quotas and policies, rights that are missing or taken away, a terminal that dies at each step, an undo that is
slow, a person who keeps at the last second. The program is run as a person runs it. Needs Linux, openssl and the internet; the nodes
are stand-ins that run kubectl pods for real (see plane.py)."""

from __future__ import annotations

import json
import os
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

from plane import Api, Nodes, Plane, World, until  # noqa: E402

APPS, RBAC, BATCH = "/apis/apps/v1/namespaces/{}", "/apis/rbac.authorization.k8s.io/v1/namespaces/{}", "/apis/batch/v1/namespaces/{}"
CORE = "/api/v1/namespaces/{}"
OURS = (BATCH + "/cronjobs", BATCH + "/jobs", CORE + "/secrets", CORE + "/configmaps", CORE + "/serviceaccounts", RBAC + "/roles",
        RBAC + "/rolebindings")
ALL = ["get", "list", "watch", "create", "update", "patch", "delete"]


def bare(obj):
    """What a person could see of an object."""
    meta = obj["metadata"]
    notes = {k: v for k, v in (meta.get("annotations") or {}).items() if k != "deployment.kubernetes.io/revision"}
    return {**{k: v for k, v in obj.items() if k not in ("metadata", "status")}, "labels": meta.get("labels") or {}, "annotations": notes}


def owners(obj):
    return sorted((f["manager"], f["operation"], json.dumps(f["fieldsV1"], sort_keys=True)) for f in obj["metadata"]["managedFields"]
                  if not f.get("subresource") and f["manager"] != "kube-controller-manager")


class Scene:
    def __init__(self, name, plane, admin, nodes, labels=None):
        self.ns, self.plane, self.admin, self.nodes = "t-" + name.replace("_", "-"), plane, admin, nodes
        self.told, self.wrong, self.homes = [], [], {}
        admin("POST", "/api/v1/namespaces", {"metadata": {"name": self.ns, "labels": labels or {}}})
        self.may("sam", "admin")
        self.dir = tempfile.mkdtemp(prefix="scene-")

    def may(self, user, role, kind="ClusterRole"):
        self.admin("POST", RBAC.format(self.ns) + "/rolebindings", {
            "metadata": {"name": user}, "subjects": [{"kind": "User", "name": user, "apiGroup": "rbac.authorization.k8s.io"}],
            "roleRef": {"kind": kind, "name": role, "apiGroup": "rbac.authorization.k8s.io"}})

    def check(self, ok, what, detail=""):
        self.told.append(f"  {'✓' if ok else '✗ WRONG:'} {what}" + ("" if ok else f"  {str(detail)[:1500]}"))
        if not ok:
            self.wrong.append(what)
        return ok

    # ── the person ───────────────────────────────────────────────────────

    def env(self, user="sam", home="me", **more):
        d = os.path.join(self.dir, home)
        os.makedirs(d, exist_ok=True)
        return {**os.environ, "HOME": d, "SNIFFDOG_HOME": os.path.join(d, ".sniffdog"), "KUBECONFIG": self.plane.configs[user], "COLUMNS": "150",
                "PATH": f"{self.plane.dir}/bin:{os.environ['PATH']}", "SNIFFDOG_USER": user, "SNIFFDOG_UNATTENDED_APPROVE": "1",
                "SNIFFDOG_PROMETHEUS": "off", "SNIFFDOG_TELEMETRY": "off", "NO_COLOR": "1", "PYTHONPATH": os.path.abspath(os.path.join(HERE, "..", "..")), **more}

    def sd(self, *args, user="sam", home="me", piped="", die=None, show=True, **more):
        how = [os.path.abspath(__file__), "--die", str(die)] if die is not None else ["-m", "sniffdog.cli"]
        r = subprocess.run([sys.executable, *how, *args], input=piped, capture_output=True, text=True, timeout=600, env=self.env(user, home, **more),
                           cwd=self.dir)
        out = r.stdout + r.stderr
        if show:
            self.told.append(f"  $ sniffdog {' '.join(args)}   (as {user}) → {r.returncode}\n" + "\n".join("      " + x for x in out.rstrip().splitlines()[:40]))
        return r.returncode, " ".join(out.split())

    def kubectl(self, *args, piped=""):
        r = subprocess.run([self.plane.kubectl, *args], input=piped, capture_output=True, text=True, timeout=60, env=self.env("admin", "admin"))
        return r.returncode, (r.stdout + r.stderr).strip()

    def tried(self, *command, lasts="1m", **kw):
        """A change on a timer in the cluster, which must have shown that it works there; its id."""
        code, out = self.sd("try", "--detach", "--for", lasts, "--", *command, **kw)
        self.check(code == 0 and "armed in the cluster" in out, "it is armed in the cluster", out)
        found = re.search(r"ch_\w+", out)
        return found.group(0) if found else ""

    # ── the cluster ──────────────────────────────────────────────────────

    def deploy(self, name="web", replicas=2, image="shop/app:1", **spec):
        self.admin("POST", APPS.format(self.ns) + "/deployments", {"metadata": {"name": name, "labels": {"app": name}}, "spec": {
            "replicas": replicas, "selector": {"matchLabels": {"app": name}}, "template": {"metadata": {"labels": {"app": name}}, "spec": {
                "terminationGracePeriodSeconds": 1, "containers": [{"name": "app", "image": image, "env": [{"name": "A", "value": "1"}]}]}}, **spec}})
        until(lambda: self.get(name)["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision"), 30)
        return self.get(name)

    def get(self, name="web", kind="deployments"):
        base = APPS if kind == "deployments" else CORE
        return self.admin.get(base.format(self.ns) + f"/{kind}/{name}")

    def ours(self):
        return [f"{p.rsplit('/', 1)[1]}/{o['metadata']['name']}" for p in OURS for o in self.admin("GET", p.format(self.ns)).get("items") or []
                if o["metadata"]["name"].startswith("sniffdog-undo")]

    def nothing_left(self, seconds=40):
        self.check(until(lambda: not self.ours(), seconds) is not None, "nothing of the timer is left in the cluster", self.ours())

    def back(self, was, name="web", kind="deployments", seconds=200):
        done = until(lambda: bare(self.get(name, kind)) == bare(was), seconds, 1.0)
        self.check(done, f"{name} is as it was, to the letter", {"was": bare(was), "is": bare(self.get(name, kind) or was)})

    def undone_pods(self):
        return [j for j in self.nodes.world.jobs if j["ns"] == self.ns and "-check-" not in j["pod"]]


# ── where companies run it ───────────────────────────────────────────────────

def restricted(s):
    """Pod Security "restricted": the undo's pod is let in, and does its work."""
    s.admin("PATCH", f"/api/v1/namespaces/{s.ns}", {"metadata": {"labels": {"pod-security.kubernetes.io/enforce": "restricted"}}},
            kind="application/merge-patch+json")
    was = s.deploy()
    s.tried("kubectl", "-n", s.ns, "set", "image", "deploy/web", "app=shop/app:2")
    s.back(was)
    s.nothing_left()


def quota(s):
    """A quota that asks for requests and limits, and a LimitRange that is tighter than what the undo would take."""
    s.admin("POST", CORE.format(s.ns) + "/resourcequotas", {"metadata": {"name": "q"}, "spec": {"hard": {
        "requests.cpu": "2", "requests.memory": "2Gi", "limits.cpu": "2", "limits.memory": "2Gi", "pods": "10"}}})
    s.admin("POST", CORE.format(s.ns) + "/limitranges", {"metadata": {"name": "l"}, "spec": {"limits": [
        {"type": "Container", "max": {"cpu": "100m", "memory": "512Mi"}, "min": {"cpu": "20m", "memory": "64Mi"},
         "maxLimitRequestRatio": {"cpu": "1"}}]}})
    until(lambda: s.get("q", "resourcequotas").get("status", {}).get("used"), 30)
    was = s.deploy(replicas=0)
    s.tried("kubectl", "-n", s.ns, "set", "env", "deploy/web", "A=2")
    s.back(was)
    s.nothing_left()


def quota_full(s):
    """No room for one more pod: said before anything is run."""
    s.admin("POST", CORE.format(s.ns) + "/resourcequotas", {"metadata": {"name": "q"}, "spec": {"hard": {"pods": "0"}}})
    until(lambda: s.get("q", "resourcequotas").get("status", {}).get("used"), 30)
    was = s.deploy()
    code, out = s.sd("try", "--detach", "--", "kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5")
    s.check(code == 1 and "exceeded quota" in out and "Nothing was run" in out and bare(s.get()) == bare(was), "nothing was run", out)


def policy(s):
    """A rule of the company that the undo's pod breaks: the terminal does it instead, and says so."""
    s.admin("PATCH", f"/api/v1/namespaces/{s.ns}", {"metadata": {"labels": {"needs-team": "yes"}}}, kind="application/merge-patch+json")
    base = "/apis/admissionregistration.k8s.io/v1"
    s.admin("POST", f"{base}/validatingadmissionpolicies", {"metadata": {"name": "team"}, "spec": {
        "matchConstraints": {"resourceRules": [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]},
        "validations": [{"expression": "has(object.metadata.labels) && 'team' in object.metadata.labels", "message": "every pod names its team"}]}})
    s.admin("POST", f"{base}/validatingadmissionpolicybindings", {"metadata": {"name": "team"}, "spec": {
        "policyName": "team", "validationActions": ["Deny"], "matchResources": {"namespaceSelector": {"matchLabels": {"needs-team": "yes"}}}}})
    was = s.deploy(replicas=0)
    time.sleep(8)  # the server takes a moment to know a new policy
    code, out = s.sd("try", "--for", "1m", "--", "kubectl", "-n", s.ns, "set", "env", "deploy/web", "A=2")
    s.check("every pod names its team" in out and "in this terminal only" in out and "armed in the cluster" not in out, "it is said why", out)
    s.check("undone: time ran out" in out, "and the terminal undid it", out)
    s.back(was)


def no_image(s):
    """The machines can't get the image: no "armed", and the terminal stays."""
    s.nodes.no_image.add(s.ns)
    was = s.deploy()
    code, out = s.sd("try", "--detach", "--for", "2m", "--", "kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5")
    s.check("can't be pulled there (ImagePullBackOff)" in out and "this terminal stays" in out and "armed in the cluster" not in out, "said", out)
    s.back(was, seconds=5)
    s.nothing_left()


# ── rights ───────────────────────────────────────────────────────────────────

def account(s, *cronjobs):
    """eve: may do everything here but what is missing in ``cronjobs``."""
    rule = lambda group, resources, verbs=ALL: {"apiGroups": [group], "resources": resources, "verbs": list(verbs)}  # noqa: E731
    s.admin("POST", RBAC.format(s.ns) + "/roles", {"metadata": {"name": "most"}, "rules": [
        rule("", ["pods", "configmaps", "secrets", "services", "serviceaccounts", "events", "limitranges"]), rule("batch", ["jobs"]),
        rule("batch", ["cronjobs"], cronjobs), rule("rbac.authorization.k8s.io", ["roles", "rolebindings"]),
        rule("apps", ["deployments", "deployments/scale", "statefulsets", "daemonsets", "replicasets"]), rule("autoscaling", ["horizontalpodautoscalers"])]})
    s.may("eve", "most", "Role")


def may_not_delete(s):
    """Whoever keeps it may not delete the timer: it is switched off, and that is what is said."""
    account(s, "get", "list", "create", "patch")
    s.deploy()
    rid = s.tried("kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5")
    code, out = s.sd("try", "keep", rid, user="eve")
    s.check(code == 0 and "✓ kept" not in out and "switched off" in out and "could not be removed" in out, "not called kept", out)
    time.sleep(150)
    s.check(s.get()["spec"]["replicas"] == 5 and not s.undone_pods(), "nothing put it back", s.undone_pods())
    code, out = s.sd("try")
    s.check("kept" in out and "switched off" not in out, "somebody who may comes by, and it is removed", out)
    s.nothing_left()


def may_not_touch(s):
    """Whoever keeps it may neither delete nor switch off the timer: it is not kept, and it does go back."""
    account(s, "get", "list", "create")
    was = s.deploy()
    rid = s.tried("kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5")
    code, out = s.sd("try", "keep", rid, user="eve")
    s.check(code == 1 and "✗ not kept" in out and "is still armed in the cluster" in out and f"kubectl --context production -n {s.ns} delete cronjob"
            in out, "said first and loud", out)
    s.back(was)
    code, out = s.sd("try", user="eve")
    s.check("reverted at the deadline" in out and "on a timer" not in out, "and the list says what became of it, at once", out)


def may_not_arm(s):
    """An account that may not delete CronJobs can't arm one either (it can't give away a right it has not)."""
    account(s, "get", "list", "create", "patch")
    was = s.deploy()
    code, out = s.sd("try", "--detach", "--", "kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5", user="eve")
    s.check(code == 1 and "lacks delete on cronjobs" in out and "Nothing was run" in out, "said before anything is run", out)
    code, out = s.sd("try", "--for", "1m", "--", "kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5", user="eve")
    s.check("in this terminal only" in out and "undone: time ran out" in out, "the terminal does it", out)
    s.back(was, seconds=5)


# ── a terminal that dies ─────────────────────────────────────────────────────

def dies(s):
    """The terminal is killed before each of the timer's objects is made. The cluster clears away what is there, by itself."""
    for n in range(7):
        s.deploy(f"web{n}", replicas=0)
    for n in range(7):
        home = f"home{n}"
        code, _ = s.sd("try", "--detach", "--", "kubectl", "-n", s.ns, "scale", f"deploy/web{n}", "--replicas=3", home=home, die=n, show=False)
        code2, out = s.sd("try", home=home, show=n in (0, 4, 6)) if n % 2 == 0 else (0, "")
        s.check(code == 137, f"killed at {n}", code)
        if n % 2 == 0:
            s.check(("nothing undoes it any more" in out) == (n < 6) and ("had been tried out" in out) == (n == 6), f"{n}: the next look says how it stands", out)
    left = s.ours()
    s.told.append(f"  left: {left}")
    keepers = [x.split("/")[1] for x in left if x.endswith("-keeper")]
    s.check(len(keepers) == 4, "only what nobody looked after is left, each with its keeper", left)
    for k in keepers:
        s.admin("PATCH", BATCH.format(s.ns) + f"/jobs/{k}", {"spec": {"activeDeadlineSeconds": 1}}, kind="application/merge-patch+json")
    s.nothing_left(90)


def closed(s):
    """The session drops, or a tool ends the program, while only the terminal guards the change: it is undone, though nobody can read
    about it any more."""
    for how in ("SIGHUP", "SIGTERM"):
        name = how.lower()
        was = s.deploy(name)
        p = subprocess.Popen([sys.executable, "-m", "sniffdog.cli", "try", "--no-cluster-timer", "--", "kubectl", "-n", s.ns, "scale",
                              f"deploy/{name}", "--replicas=5"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=s.env(home=how), cwd=s.dir)
        until(lambda: s.get(name)["spec"]["replicas"] == 5, 60)
        time.sleep(8)
        p.stdout.close()  # nobody listens
        p.send_signal(getattr(signal, how))
        p.wait(40)
        s.back(was, name, seconds=3)


# ── the last second, and after it ────────────────────────────────────────────

def last_second(s):
    """Seven people keep their change around the second in which the cluster undoes it. What each is told is what happens."""
    after = (-4, -1, 0, 1, 2, 4, 8)
    for i in range(len(after)):
        s.deploy(f"web{i}", replicas=1)
    ids, said = {}, {}

    def arm(i):
        ids[i] = s.tried("kubectl", "-n", s.ns, "scale", f"deploy/web{i}", "--replicas=3", home=f"home{i}")

    threads = [threading.Thread(target=arm, args=(i,)) for i in range(len(after))]
    [t.start() for t in threads], [t.join() for t in threads]

    def keep(i):
        record = json.load(open(f"{s.dir}/home{i}/.sniffdog/changes/{ids[i]}.json"))
        turn = record["deadline"] // 60 * 60 + 60
        time.sleep(max(0.0, turn + after[i] - 1.2 - time.time()))  # the program takes about a second to start
        said[i] = s.sd("try", "keep", ids[i], home=f"home{i}")

    threads = [threading.Thread(target=keep, args=(i,)) for i in range(len(after))]
    [t.start() for t in threads], [t.join() for t in threads]
    time.sleep(75)
    for i in range(len(after)):
        code, out = said[i]
        now, kept = s.get(f"web{i}")["spec"]["replicas"], "✓ kept" in out
        s.check(now == (3 if kept else 1) and (code == 0) == kept and (kept or "too late" in out), f"kept at {after[i]:+d} s: {'kept' if kept else 'too late'}, and {now} pods", out)
    s.nothing_left()


def slow(s):
    """The undo's pod takes long to start: it is left alone, and nobody is told that nothing was watching."""
    was = s.deploy()
    rid = s.tried("kubectl", "-n", s.ns, "set", "image", "deploy/web", "app=shop/app:2")
    s.nodes.slow[s.ns] = 130
    until(lambda: [x for x in s.ours() if re.search(r"jobs/sniffdog-undo-\w+-0-\d", x)], 200, 1.0)
    time.sleep(100)
    code, out = s.sd("try")
    s.check("being undone right now" in out and bare(s.get()) != bare(was), "it is still being undone", out)
    code, out = s.sd("try", "keep", rid)
    s.check(code == 1 and "too late" in out, "a keep waits, and hears that it was too late", out)
    s.back(was, seconds=5)
    s.nothing_left()


def more_time(s):
    """Five more minutes: the cluster has them too, and its keeper outlasts them."""
    s.deploy()
    rid = s.tried("kubectl", "-n", s.ns, "scale", "deploy/web", "--replicas=5", lasts="2m")
    program = ("import json,sys; from backend.harness import undo as U; from sniffdog import try_cli as T; r=U.load(sys.argv[1]); c=T._connect_to(r); "
               "print(T.extend(r, 300, c))")
    jobs = lambda: next(o for o in s.admin("GET", BATCH.format(s.ns) + "/jobs")["items"] if o["metadata"]["name"].endswith("-keeper"))  # noqa: E731
    crons = lambda: [o["spec"]["schedule"] for o in s.admin("GET", BATCH.format(s.ns) + "/cronjobs")["items"]]  # noqa: E731
    was, lasted = crons(), jobs()["spec"]["activeDeadlineSeconds"]
    r = subprocess.run([sys.executable, "-c", program, rid], capture_output=True, text=True, env=s.env(), cwd=s.dir)
    s.check("+5m: now reverts at" in r.stdout and crons() != was and jobs()["spec"]["activeDeadlineSeconds"] >= lasted + 290, "moved",
            (r.stdout, r.stderr[-500:], was, crons(), lasted, jobs()["spec"]["activeDeadlineSeconds"]))
    code, out = s.sd("try", "undo", rid)
    s.check(code == 0 and s.get()["spec"]["replicas"] == 2, "undone by hand", out)
    s.nothing_left()


# ── what goes back ───────────────────────────────────────────────────────────

def manifest(s, image, replicas, kind="Deployment", **more):
    doc = {"apiVersion": "apps/v1", "kind": kind, "metadata": {"name": "web", "namespace": s.ns, "labels": {"app": "web", **more.pop("labels", {})}},
           "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": "web"}}, "template": {
               "metadata": {"labels": {"app": "web"}}, "spec": {"containers": [{"name": "app", "image": image, "env": [{"name": "PIN", "value": "hunter2"}]}]}}, **more}}
    path = os.path.join(s.dir, f"{image.replace('/', '-').replace(':', '-')}.yaml")
    with open(path, "w") as f:
        json.dump(doc, f)
    return path


def applied(s):
    """`kubectl apply` of a manifest that changes the pods, their number, a label and a setting, and drops one: all of it goes back, with
    kubectl's own note, so that the next apply does again what this one did."""
    one = manifest(s, "shop/app:1", 2, minReadySeconds=3)
    two = manifest(s, "shop/app:2", 4, labels={"tier": "gold"}, strategy={"type": "Recreate"})
    s.kubectl("apply", "-f", one)
    until(lambda: s.get()["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision"), 30)
    was = s.get()
    s.tried("kubectl", "apply", "-f", two)  # the namespace is in the file only
    changed = bare(s.get())
    s.check("minReadySeconds" not in changed["spec"] and changed["spec"]["replicas"] == 4, "it was changed", changed)
    held = [n for n in ("secrets", "configmaps") for o in s.admin("GET", CORE.format(s.ns) + f"/{n}")["items"]
            if o["metadata"]["name"].startswith("sniffdog-undo") and ("hunter2" in json.dumps(o) or n == "secrets")]
    s.check(held == ["secrets"], "the copy is in a Secret, and nowhere else", held)
    s.back(was)
    s.nothing_left()
    s.kubectl("apply", "-f", two)
    s.check(bare(s.get()) == changed, "the same apply does the same again", {"first": changed, "now": bare(s.get())})


def server_side(s):
    """Fields have owners (server-side apply): after the undo each has the one it had, and the next apply meets no conflict."""
    for how in ("cluster", "hand"):
        one, two = manifest(s, "shop/app:1", 2, minReadySeconds=3), manifest(s, "shop/app:2", 4, revisionHistoryLimit=4)
        apply = ("kubectl", "apply", "--server-side", "--field-manager=team-a", "-f")
        s.kubectl("delete", "deploy", "web", "-n", s.ns, "--ignore-not-found")
        s.kubectl(*apply[1:], one)
        until(lambda: s.get()["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision"), 30)
        was = s.get()
        rid = s.tried(*apply, two, lasts="1m" if how == "cluster" else "10m")
        if how == "hand":
            s.sd("try", "undo", rid)
        s.back(was)
        s.check(until(lambda: owners(s.get()) == owners(was), 20), f"by {how}: every field has the owner it had", (owners(was), owners(s.get())))
        s.nothing_left()
        code, out = s.kubectl(*apply[1:], one)
        s.check(code == 0, "the next apply meets no conflict", out)


def scaled_meanwhile(s):
    """The pods and their number were changed, and an autoscaler moved the number: the pods go back, the number stays."""
    s.deploy()
    s.kubectl("apply", "-f", manifest(s, "shop/app:1", 2))
    s.tried("kubectl", "apply", "-f", manifest(s, "shop/app:2", 4))
    s.kubectl("scale", "deploy/web", "-n", s.ns, "--replicas=7")
    image = lambda: s.get()["spec"]["template"]["spec"]["containers"][0]["image"]  # noqa: E731
    s.check(until(lambda: image() == "shop/app:1", 200, 1.0), "the pods went back", image())
    until(lambda: any("replicas" in j["pod"] for j in s.undone_pods()), 60)
    time.sleep(95)
    s.check(s.get()["spec"]["replicas"] == 7, "the number is left as it is", s.get()["spec"]["replicas"])
    code, out = s.sd("try")
    s.check("not undone" in out and "was edited after your command" in out, "and that is said", out)
    s.nothing_left()


def config(s):
    """One key of a ConfigMap: it goes back, and the other keys were never copied."""
    s.admin("POST", CORE.format(s.ns) + "/configmaps", {"metadata": {"name": "cfg"}, "data": {"MODE": "a", "DB_URL": "postgres://u:hunter2@db"}})
    was = s.get("cfg", "configmaps")
    s.tried("kubectl", "-n", s.ns, "patch", "cm", "cfg", "-p", '{"data":{"MODE":"b","NEW":"1"}}')
    copies = [json.dumps(o) for n in ("secrets", "configmaps") for o in s.admin("GET", CORE.format(s.ns) + f"/{n}")["items"]
              if o["metadata"]["name"].startswith("sniffdog-undo")]
    import base64

    plain = " ".join(base64.b64decode(v).decode() for c in copies for v in (json.loads(c).get("data") or {}).values() if json.loads(c).get("type"))
    s.check(copies and "hunter2" not in " ".join(copies) + plain and "MODE" in plain, "only the changed keys are in the copy", plain)
    s.back(was, "cfg", "configmaps")
    s.nothing_left()


def services(s):
    """A deleted Service comes back with its address, or it is said that it has another."""
    make = lambda n: s.admin("POST", CORE.format(s.ns) + "/services", {"metadata": {"name": n}, "spec": {  # noqa: E731
        "type": "NodePort", "selector": {"app": "web"}, "ports": [{"port": 80}]}})
    one, two = make("one"), make("two")
    s.tried("kubectl", "-n", s.ns, "delete", "svc", "one")
    rid = s.tried("kubectl", "-n", s.ns, "delete", "svc", "two", lasts="10m", home="other")
    address = two["spec"]["clusterIP"]
    s.admin("POST", CORE.format(s.ns) + "/services", {"metadata": {"name": "thief"}, "spec": {"clusterIP": address, "ports": [{"port": 80}]}})
    code, out = s.sd("try", "undo", rid, home="other")
    new = s.get("two", "services")["spec"]["clusterIP"]
    s.check(code == 0 and new != address and f"it has another address now (it was {address})" in out, "the new address is said", (new, out))
    s.check(until(lambda: s.get("one", "services"), 200, 1.0), "the timer made the other one again")
    now = s.get("one", "services")["spec"]
    s.check(now["clusterIP"] == one["spec"]["clusterIP"] and now["ports"] == one["spec"]["ports"], "with its address and port", now)
    s.nothing_left()


def commands(s):
    """What each kubectl command will touch is known beforehand, and goes back by hand: the namespace stands in the files alone."""
    s.kubectl("apply", "-f", manifest(s, "shop/app:1", 2))
    s.kubectl("rollout", "status", "deploy/web", "-n", s.ns, "--timeout=60s")
    s.kubectl("set", "image", "deploy/web", "-n", s.ns, "app=shop/app:0")
    until(lambda: s.get()["metadata"]["annotations"].get("deployment.kubernetes.io/revision") == "2", 30)
    two = manifest(s, "shop/app:2", 4)
    for command in ("apply -f FILE", "apply -f -", "replace -f FILE", "replace --force -f FILE", "delete -f FILE", "delete deploy web -n NS",
                    "delete deploy -l app=web -n NS", "delete deploy --all -n NS", "rollout undo deploy/web -n NS", "rollout restart deploy/web -n NS",
                    "rollout pause deploy/web -n NS", "scale --replicas=5 -f FILE", "label -f FILE a=b", "annotate deploy web a=b -n NS",
                    "set env deploy --all B=2 -n NS", "patch deploy web -n NS -p {\"spec\":{\"paused\":true}}", "set resources deploy/web -n NS --limits=cpu=1"):
        if command.startswith("rollout undo"):  # there has to be a version to go back to
            s.kubectl("set", "image", "deploy/web", "-n", s.ns, "app=shop/app:older")
            until(lambda: s.get()["metadata"]["annotations"].get("deployment.kubernetes.io/revision", "1") != "1", 30)
        was = s.get()
        args = [two if a == "FILE" else s.ns if a == "NS" else a for a in command.split()]
        code, out = there_and_back(s, args, open(two).read() if "-" in args else "")
        ok = "changed" in out and code == 0
        s.check(ok and until(lambda: bare(s.get()) == bare(was), 15), f"kubectl {command}", (out, bare(was), bare(s.get() or was)))
    code, out = s.sd("try", "--detach", "--", "kubectl", "-n", s.ns, "create", "secret", "generic", "x", "--from-literal=a=hunter2")
    s.check(code == 2 and "no undo for secret/x" in out and s.get("x", "secrets") is None, "a Secret: not run, and said", out)


def there_and_back(s, args, piped):
    code, out = s.sd("try", "--detach", "--for", "10m", "--", "kubectl", *args, piped=piped, show=False)
    if code:
        return code, out
    code, more = s.sd("try", "undo", re.search(r"ch_\w+", out).group(0), show=False)
    return code, out + more


def namespace_going(s):
    """The namespace is being deleted: no timer can be made there, and that is said."""
    s.deploy()
    s.admin("PATCH", APPS.format(s.ns) + "/deployments/web", {"metadata": {"finalizers": ["example.com/hold"]}}, kind="application/merge-patch+json")
    s.admin("DELETE", f"/api/v1/namespaces/{s.ns}")
    code, out = s.sd("try", "--for", "1m", "--", "kubectl", "-n", s.ns, "label", "deploy/web", "a=b", user="admin")
    s.check("is being deleted" in out and "in this terminal only" in out, "said", out)
    s.check("undone: time ran out" in out and "a" not in s.get()["metadata"]["labels"], "and undone from here", out)
    s.admin("PATCH", APPS.format(s.ns) + "/deployments/web", {"metadata": {"finalizers": None}}, kind="application/merge-patch+json")


def disks(s):
    """A database that takes its disks with it is not deleted on a timer, and one that a script has deleted is never called undone."""
    base, storage = APPS.format(s.ns) + "/statefulsets", CORE.format(s.ns) + "/persistentvolumeclaims"

    def claims(of):
        found = [c["metadata"] for c in s.admin("GET", storage).get("items") or [] if not c["metadata"].get("deletionTimestamp")]
        return {c["name"]: (c["uid"], bool(c.get("ownerReferences"))) for c in found if c["name"].startswith(f"data-{of}-")}

    def body(name, **policy):
        return {"apiVersion": "apps/v1", "kind": "StatefulSet", "metadata": {"name": name, "namespace": s.ns, "labels": {"app": name}}, "spec": {
            "replicas": 2, "serviceName": name, "podManagementPolicy": "Parallel", "selector": {"matchLabels": {"app": name}},
            "persistentVolumeClaimRetentionPolicy": policy, "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {
                "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}}],
            "template": {"metadata": {"labels": {"app": name}}, "spec": {"terminationGracePeriodSeconds": 1,
                                                                        "containers": [{"name": "db", "image": "shop/db:1"}]}}}}

    def make(name, tied, **policy):
        s.admin("POST", base, body(name, **policy))
        s.check(until(lambda: [t for _, t in claims(name).values()] == [tied] * 2, 60), f"{name} has two disks" + ", tied to it" * tied, claims(name))

    s.deploy()
    make("db", True, whenDeleted="Delete", whenScaled="Delete")
    code, out = s.sd("try", "--", "kubectl", "-n", s.ns, "delete", "statefulset", "db")
    s.check(code == 2 and "with it, its disks data-db-0 and data-db-1" in out and len(claims("db")) == 2, "not deleted, and why", out)
    code, out = s.sd("try", "--", "kubectl", "-n", s.ns, "scale", "statefulset", "db", "--replicas=1")
    s.check(code == 2 and "takes pods away from statefulset/db and, with them, the disk data-db-1" in out and len(claims("db")) == 2, "not made smaller", out)
    s.kubectl("-n", s.ns, "patch", "statefulset", "db", "-p", '{"spec":{"persistentVolumeClaimRetentionPolicy":{"whenDeleted":"Retain"}}}')
    until(lambda: not any(t for _, t in claims("db").values()), 30)
    had = claims("db")
    code, out = there_and_back(s, ["-n", s.ns, "delete", "statefulset", "db"], "")
    s.check(code == 0 and s.admin.get(f"{base}/db") and claims("db") == had, "as it advises, the disks stay: it goes and comes back to them", (out, had, claims("db")))

    make("cache", True, whenDeleted="Delete")
    script = f"kubectl -n {s.ns} delete statefulset cache && kubectl -n {s.ns} label deploy/web a=b"
    code, out = s.sd("try", "--namespace", s.ns, "--for", "1m", "--", "sh", "-c", script)
    s.check("statefulset/cache (its disks data-cache-0 and data-cache-1 went with it, and it would come back empty)" in out, "a script: said", out)
    s.check(s.admin.get(f"{base}/cache") is None and "a" not in s.get()["metadata"]["labels"], "the rest is undone, the database is not made again empty", out)
    s.check(until(lambda: not claims("cache"), 30) is not None, "Kubernetes has deleted its disks", claims("cache"))

    make("old", False, whenDeleted="Retain")
    s.kubectl("-n", s.ns, "delete", "statefulset", "old")
    had, path = claims("old"), os.path.join(s.dir, "old.json")
    with open(path, "w") as f:
        json.dump(body("old", whenDeleted="Delete"), f)
    code, out = s.sd("try", "--for", "1m", "--", "kubectl", "apply", "-f", path)
    s.check("an undo would delete its disks data-old-0 and data-old-1, which it has found here" in out and s.admin.get(f"{base}/old") is not None
            and {n: u for n, (u, _) in claims("old").items()} == {n: u for n, (u, _) in had.items()}, "no undo deletes disks that were there before", (out, had, claims("old")))


SCENES = [disks, restricted, quota, quota_full, policy, no_image, may_not_delete, may_not_touch, may_not_arm, dies, closed, last_second, slow, more_time, applied,
          server_side, scaled_meanwhile, config, services, commands, namespace_going]


def die_at(n, args):
    """The program, killed just before it makes the n-th object of a timer."""
    from kubernetes import client

    count = iter(range(99))
    for api, kinds in ((client.CoreV1Api, ("service_account", "config_map", "secret")), (client.BatchV1Api, ("job", "cron_job")),
                       (client.RbacAuthorizationV1Api, ("role", "role_binding"))):
        for kind in kinds:
            real = getattr(api, f"create_namespaced_{kind}")

            def create(self, *a, _real=real, **k):
                if next(count) == n:
                    os._exit(137)
                return _real(self, *a, **k)

            setattr(api, f"create_namespaced_{kind}", create)
    sys.argv = ["sniffdog", *args]
    runpy.run_module("sniffdog.cli", run_name="__main__")


def main():
    if sys.argv[1:2] == ["--die"]:
        return die_at(int(sys.argv[2]), sys.argv[3:])
    version = sys.argv[1] if len(sys.argv) > 1 else "v1.34.1"
    wanted = [f for f in SCENES if not sys.argv[2:] or f.__name__ in sys.argv[2:]]
    plane = Plane(version, {"admin": ("admin", "system:masters"), "sam": ("sam", ""), "eve": ("eve", "")})
    admin = Api(plane.client("admin"))
    try:
        if not until(lambda: admin("GET", "/api/v1/namespaces/kube-system"), 120):
            print(open(f"{plane.dir}/api.log").read()[-1500:])
            sys.exit("the API server did not start")
        until(lambda: admin.get("/apis/rbac.authorization.k8s.io/v1/clusterroles/admin").get("rules"), 60)
        nodes = Nodes(plane, admin, World())
        nodes.start()
        print(f"Kubernetes {admin('GET', '/version')['gitVersion']}, {len(wanted)} scenes", flush=True)
        results, lock, places = {}, threading.Lock(), threading.Semaphore(int(os.environ.get("AT_ONCE", "8")))

        def go(fn):
            with places:
                began, s = time.time(), Scene(fn.__name__, plane, admin, nodes)
                try:
                    fn(s)
                except BaseException as exc:  # noqa: BLE001
                    s.wrong.append(f"{type(exc).__name__}: {exc}")
                    s.told.append(traceback.format_exc()[-1500:])
                with lock:
                    results[fn.__name__] = s.wrong
                    print(f"\n── {fn.__name__}: {(fn.__doc__ or '').strip()} ({time.time() - began:.0f} s)\n" + "\n".join(s.told), flush=True)

        threads = [threading.Thread(target=go, args=(fn,)) for fn in wanted]
        [t.start() for t in threads], [t.join() for t in threads]
        wrong = {k: v for k, v in results.items() if v}
        print(f"\n{'ALL RIGHT' if not wrong else 'WRONG'}: {len(results) - len(wrong)} of {len(results)} scenes on {version}")
        print(json.dumps(wrong, indent=1) if wrong else "")
        return bool(wrong)
    finally:
        plane.stop()


if __name__ == "__main__":
    os._exit(main() or 0)
