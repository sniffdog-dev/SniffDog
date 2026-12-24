"""A change on a part of a workload's own pods, on a real control plane: python tests/control_plane/check_parts.py [version] [journey ...]

Needs Linux, openssl and the internet (it fetches the Kubernetes release). Every journey has a namespace of its own and a user
who may do there what the ClusterRole "admin" allows. The nodes and Prometheus are stand-ins (see plane.py); the API server, the
controllers, kubectl and what service accounts may do are real."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

from plane import Api, Nodes, Plane, World, prometheus, until  # noqa: E402

from backend.harness import FixHarness, FixMemory, kinds  # noqa: E402
from backend.harness import parts as P  # noqa: E402
from backend.harness.causal import CausalConfig  # noqa: E402
from backend.harness.collab import Workspace  # noqa: E402
from backend.harness.executors import K8sDeploymentExecutor  # noqa: E402
from backend.harness.prometheus import PrometheusMetricSource  # noqa: E402
from backend.harness.referee import Referee, Refused, Submission  # noqa: E402

ODD = "a&b <c> \"q\" é ü 😀 \u2028 \\ end"  # what JSON writers disagree on
PLURAL = {"statefulset": "statefulsets", "daemonset": "daemonsets", "deployment": "deployments"}


class Gone(BaseException):
    """This machine is switched off."""


class Journey:
    def __init__(self, name, plane, admin, prom, world, nodes):
        self.name, self.ns, self.plane, self.admin, self.world, self.nodes = name, name.replace("_", "-"), plane, admin, world, nodes
        self.told, self.wrong, self.record = [], [], None
        admin("POST", "/api/v1/namespaces", {"metadata": {"name": self.ns}})
        admin("POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{self.ns}/rolebindings", {
            "metadata": {"name": "sam"}, "subjects": [{"kind": "User", "name": "sam", "apiGroup": "rbac.authorization.k8s.io"}],
            "roleRef": {"kind": "ClusterRole", "name": "admin", "apiGroup": "rbac.authorization.k8s.io"}})
        memory, self.ex = FixMemory(), K8sDeploymentExecutor.on(plane.client("sam"))
        self.h = FixHarness(memory, [], PrometheusMetricSource(prom), self.ex, poll_interval=2.0,
                            causal=CausalConfig(batch_seconds=10, warmup_seconds=20))
        self.h.subscribe(lambda e: self.told.append(f"{time.strftime('%H:%M:%S')} {e['type']}: {e['content'][:260]}"))
        ws = Workspace(memory)
        self.agent, _ = ws.create_agent("bits")
        self.ref = Referee(self.h, workspace=ws)
        arm = self.ex.arm_part

        async def armed(ns, record, deadline):
            self.record = record
            return await arm(ns, record, deadline)

        self.ex.arm_part = armed
        advance = self.ex.advance_part

        async def advanced(ns, record):
            self.record = record
            return await advance(ns, record)

        self.ex.advance_part = advanced
        self.most_away, self.watching = 0, False

    # ── saying ───────────────────────────────────────────────────────────

    def check(self, ok, what, detail=""):
        self.told.append(f"  {'✓' if ok else '✗ WRONG:'} {what}" + ("" if ok else f"  {str(detail)[:900]}"))
        if not ok:
            self.wrong.append(what)
        return ok

    # ── the workload ─────────────────────────────────────────────────────

    def path(self, target):
        kind, name = kinds.split(target)
        return f"/apis/apps/v1/namespaces/{self.ns}/{PLURAL[kind]}/{name}"

    def template(self, name, cache="300", image="shop/app:1"):
        # a number above a million is read as a whole one by some kubectl, and as 1.00065e+09 by others
        return {"metadata": {"labels": {"app": name}}, "spec": {"terminationGracePeriodSeconds": 1, "securityContext": {"runAsUser": 1000650000}, "containers": [
            {"name": "app", "image": image, "env": [{"name": "CACHE_MB", "value": cache}, {"name": "NOTE", "value": ODD}],
             "resources": {"limits": {"memory": "512Mi"}}}]}}

    def make(self, target, replicas=5, pod=None, applied="", **spec):
        kind, name = kinds.split(target)
        template = self.template(name)
        template["spec"].update(pod or {})
        body = {"metadata": {"name": name, "labels": {"app": name}}, "spec": {
            "selector": {"matchLabels": {"app": name}}, "template": template,
            **({} if kind == "daemonset" else {"replicas": replicas}),
            **({"serviceName": name, "volumeClaimTemplates": [{"metadata": {"name": "data"}, "spec": {
                "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}}]} if kind == "statefulset" else {}), **spec}}
        self.body = {"apiVersion": "apps/v1", "kind": P.SCALES[kind], **body}
        if applied:
            self.check(self.pipeline(server_side=applied == "server side"), "their pipeline has applied it")
        else:
            self.admin("POST", f"{self.path(target).rsplit('/', 1)[0]}?fieldManager=kubectl-create", body)  # as people make it
        self.of = replicas if kind != "daemonset" else self.nodes.count
        self.target = target
        self.check(until(lambda: self.settled(), 90), f"{kinds.where(self.ns, target)} runs {self.of} pods", self.pods())
        time.sleep(25)  # its pods fill their caches
        self.was, self.before = self.obj(), self.pods()

    def obj(self):
        return self.admin("GET", self.path(self.target))

    def pods(self):
        kind, name = kinds.split(self.target)
        out = {}
        for p in self.admin("GET", f"/api/v1/namespaces/{self.ns}/pods?labelSelector=app%3D{name}").get("items") or []:
            env = {e["name"]: e.get("value") for e in p["spec"]["containers"][0].get("env") or []}
            out[p["metadata"]["name"]] = {
                "uid": p["metadata"]["uid"], "cache": env.get("CACHE_MB"), "image": p["spec"]["containers"][0]["image"],
                "node": p["spec"].get("nodeName"), "leaving": bool(p["metadata"].get("deletionTimestamp")),
                "ready": any(c["type"] == "Ready" and c["status"] == "True" for c in (p.get("status") or {}).get("conditions") or [])}
        return out

    def settled(self, cache=None, image=None, n=None):
        pods = [p for p in self.pods().values() if not p["leaving"]]
        return len(pods) == (n or self.of) and all(p["ready"] for p in pods) and all(
            (cache is None or p["cache"] == cache) and (image is None or p["image"] == image) for p in pods)

    def left_over(self):
        out = []
        for path in ("/apis/batch/v1/namespaces/{}/cronjobs", "/apis/batch/v1/namespaces/{}/jobs", "/api/v1/namespaces/{}/configmaps",
                     "/api/v1/namespaces/{}/secrets", "/api/v1/namespaces/{}/serviceaccounts",
                     "/apis/rbac.authorization.k8s.io/v1/namespaces/{}/roles"):
            out += [f"{path.rsplit('/', 1)[1]}/{o['metadata']['name']}" for o in self.admin("GET", path.format(self.ns)).get("items") or []
                    if "sniffdog" in o["metadata"]["name"]]
        return out

    def as_before(self, what="everything is as it was, to the letter"):
        now, was = self.obj(), self.was
        self.check(now["spec"] == was["spec"], what, {k: (was["spec"].get(k), now["spec"].get(k)) for k in {**now["spec"], **was["spec"]}
                                                      if was["spec"].get(k) != now["spec"].get(k)})
        notes = now["metadata"].get("annotations") or {}
        self.check(P.MARK not in notes, "no mark is left on it", notes)
        self.check(until(lambda: self.settled(cache="300", image="shop/app:1"), 90), "all pods run what they ran, and are ready", self.pods())

    # ── the test ─────────────────────────────────────────────────────────

    async def submit(self, env=None, image=None, claim=None):
        change = {"container": "app", **({"env": env} if env else {}), **({"image": image} if image else {})}
        r = await self.ref.submit(Submission(workload={"namespace": self.ns, "deployment": self.target}, change=[change], claim=claim or {
            "metric": "memory_working_set", "direction": "down", "min_effect_pct": 15, "within_seconds": 90}), self.agent)
        self.sid = r["submission_id"]
        self.told.append(f"  {r['status']} {r['verification']}: {self.ref.view(self.sid)['sentence']}")
        return r

    async def approve(self):
        began = time.time()
        done = await self.ref.approve(self.sid, by="sam", changes_production=True)
        self.told.append(f"  {done['outcome']} after {time.time() - began:.0f} s: {done['verdict']['sentence']}")
        return done

    async def abandoned(self, when):
        """The test runs until ``when()`` is true, and then this machine is gone."""
        sleep, settle = self.h._sleep, self.h._settle

        async def watched(seconds):
            await sleep(seconds)
            if when():
                raise Gone

        async def nobody(*args):
            raise Gone

        self.h._sleep, self.h._settle = watched, nobody
        try:
            await self.approve()
            self.check(False, "the test was to be interrupted")
        except Gone:
            self.told.append("  (this machine is gone)")
        finally:
            self.h._sleep, self.h._settle = sleep, settle

    async def time_is_up(self):
        """As if the timer's time had come: its jobs run within a minute or so."""
        self.check(await self.ex.reschedule_part(self.ns, self.record, time.time()), "the timer can be moved")

    def every_minute(self, *which):
        """These jobs run now, and again and again, whatever their time was."""
        for job in which:
            self.admin("PATCH", f"/apis/batch/v1/namespaces/{self.ns}/cronjobs/{P.timer_base(self.record['timer'])}-{job}",
                       {"spec": {"schedule": "* * * * *"}}, kind="application/merge-patch+json")

    def put_back(self):
        """Somebody puts the whole spec back, as a tool that keeps the cluster like Git does. Annotations it doesn't know stay."""
        self.admin("PATCH", self.path(self.target), [{"op": "replace", "path": "/spec", "value": self.was["spec"]}], kind="application/json-patch+json")

    def soon(self, when, what):
        """Do something once ``when()`` is true, while the test runs."""
        def go():
            if until(when, 150, 0.3):
                what()
        threading.Thread(target=go, daemon=True).start()

    def count_away(self):
        """From here on: how many of its pods are away at once."""
        self.watching = True

        def go():
            while self.watching:
                try:
                    pods = [p for p in self.pods().values() if not p["leaving"]]
                    self.most_away = max(self.most_away, self.of - sum(p["ready"] for p in pods))
                except Exception:  # noqa: BLE001 - it is looked at again in a moment
                    pass
                time.sleep(0.3)
        threading.Thread(target=go, daemon=True).start()

    def jobs(self):
        return [j for j in self.world.jobs if j["ns"] == self.ns]

    def finished(self, which, seconds=150):
        """What a job of the timer did, once it is through."""
        name = f"{P.timer_base(self.record['timer'])}-{which}"
        return until(lambda: next((j for j in self.jobs() if j["pod"].startswith(name)), None), seconds, 1.0)

    def job_was(self, which, ok, seconds=150):
        return self.went(self.finished(which, seconds), which, ok)

    def went(self, j, which, ok):
        if not self.check(j is not None, f"the timer's job '{which}' ran"):
            return None
        # the last step takes the job away, and its own pod with it
        good = all(code == 0 or code == "killed" and args[0] == "delete" for args, code, _ in j["steps"])
        self.check(good == ok, f"'{which}' {'did all it should' if ok else 'stopped where it should'}", j["steps"])
        for args, code, out in j["steps"]:
            self.told.append(f"      kubectl {' '.join(str(a) for a in args)[:150]} → {code} {out[:220]!r}")
        return j


    # ── the command line itself ──────────────────────────────────────────

    def sniffdog(self, *args):
        """Run it as a person would, on this cluster as "sam". What it said."""
        home = f"{self.plane.dir}/home-{self.ns}"
        r = subprocess.run([sys.executable, "-m", "sniffdog", *args], capture_output=True, text=True, timeout=240, env={
            "HOME": home, "SNIFFDOG_HOME": home, "KUBECONFIG": self.plane.configs["sam"], "SNIFFDOG_PROMETHEUS": "off",
            "SNIFFDOG_TELEMETRY": "off", "NO_COLOR": "1", "COLUMNS": "160", "PYTHONPATH": os.path.abspath(os.path.join(HERE, "..", "..")),
            "PATH": f"{self.plane.dir}/bin{os.pathsep}{os.environ['PATH']}"})
        said = (r.stdout + r.stderr).strip()
        self.told.append(f"  $ sniffdog {' '.join(args)}\n" + "\n".join(f"      {line}" for line in said.splitlines()[-14:]))
        return said

    def kubectl(self, *args):
        """A colleague at their own terminal."""
        r = subprocess.run([self.plane.kubectl, "-n", self.ns, *args], capture_output=True, text=True, env={
            "KUBECONFIG": self.plane.configs["sam"], "HOME": self.plane.dir, "PATH": os.environ["PATH"]})
        self.told.append(f"  $ kubectl {' '.join(args)[:120]}\n      {(r.stdout + r.stderr).strip()[:300]}")
        return r.returncode == 0

    def pipeline(self, image=None, cache=None, server_side=True):
        """What runs in their pipeline: kubectl apply. On the server's side it is kept who has set which field, else the file is."""
        container = self.body["spec"]["template"]["spec"]["containers"][0]
        container["image"] = image or container["image"]
        container["env"] = [{**e, "value": cache} if cache and e["name"] == "CACHE_MB" else e for e in container["env"]]
        path = f"{self.plane.dir}/{self.ns}-pipeline.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.body, f)
        return self.kubectl("apply", *(["--server-side", "--field-manager=their-pipeline"] if server_side else []), "-f", path)

    def file(self, image="shop/app:theirs", **env):
        """What this colleague keeps in their repository for the workload "mailer"."""
        template = self.template("mailer", image=image)
        template["spec"]["containers"][0]["env"] = [{"name": k, "value": v} for k, v in env.items()]
        path = f"{self.plane.dir}/{self.ns}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "mailer", "namespace": self.ns, "labels": {"app": "mailer"}}, "spec": {
                "replicas": 6, "selector": {"matchLabels": {"app": "mailer"}}, "template": template,
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}}}, f)
        return path

    def broken(self, pod):
        p = self.pods().get(pod, {})
        return p.get("image") == "shop/broken:1" and not p["ready"]


# ── the journeys ─────────────────────────────────────────────────────────────

async def set_proven(j):
    """A StatefulSet whose first pod is number 2, a change that helps, shipped."""
    j.make("statefulset/db", 5, ordinals={"start": 2})
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["verification"] == "part" and r["part"]["changed"] == ["db-6"] and r["part"]["unchanged"] == ["db-5", "db-4"], "db-6 first", r)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and done["evidence"] == "causal", "proven", done)
    now = j.pods()
    j.check([n for n, p in sorted(now.items()) if p["cache"] == "20"] == ["db-6"], "only db-6 has the change", now)
    j.check([n for n, p in sorted(now.items()) if p["uid"] == j.before[n]["uid"]] == ["db-2", "db-3"], "db-2 and db-3 were not touched", now)
    j.check(done["verdict"]["part"]["state"] == "held", "it stays there", done["verdict"]["part"])
    time.sleep(75)
    j.check([n for n, p in sorted(j.pods().items()) if p["cache"] == "20"] == ["db-6"], "and only there, a minute later", j.pods())
    guard = f"{P.timer_base(j.record['timer'])}-guard"
    j.check(any(p["metadata"]["name"].startswith(guard) for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]),
            "the guard waits in the cluster")
    done = await j.ref.promote(j.sid, approved_by="sam")
    j.check(done["promotion"] == "applied", "shipped", done)
    j.check(until(lambda: j.settled(cache="20"), 60), "all pods have it", j.pods())
    j.check(j.obj()["spec"]["updateStrategy"] == j.was["spec"]["updateStrategy"], "the hold is off", j.obj()["spec"]["updateStrategy"])
    j.check(until(lambda: not j.left_over(), 20), "nothing is left in the cluster", j.left_over())
    j.told.append(f"  {j.ref.view(j.sid)['sentence']}")


async def set_idle(j):
    """A change that does nothing goes back."""
    j.make("statefulset/db", 5)
    await j.submit(env={"LOG": "1"})
    done = await j.approve()
    j.check(done["outcome"] in ("refuted", "inconclusive"), "not proven", done)
    j.as_before()
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())


async def set_broken(j):
    """A change that breaks the pod ends at once, and the set recovers."""
    j.make("statefulset/db", 5)
    await j.submit(image="shop/broken:1")
    done = await j.approve()
    j.check(done["outcome"] == "inconclusive" and "CrashLoopBackOff" in done["detail"], "it ended because the pod broke", done)
    j.as_before()
    j.check(sum(p["uid"] != j.before[n]["uid"] for n, p in j.pods().items()) == 1, "no other pod was restarted", j.pods())


async def set_gone_broken(j):
    """This machine is gone while the changed pod is broken: Kubernetes alone would wait for it forever."""
    j.make("statefulset/db", 5)
    await j.submit(image="shop/broken:1")
    await j.abandoned(lambda: j.pods().get("db-4", {}).get("image") == "shop/broken:1" and not j.pods()["db-4"]["ready"]
                      and j.record.get("aimed"))
    await j.time_is_up()
    j.job_was("back", True)
    time.sleep(20)
    stuck = j.pods()["db-4"]
    j.check(stuck["image"] == "shop/broken:1", "the set still waits for the broken pod, as Kubernetes does", stuck)
    j.job_was("free", True, 420)
    j.as_before()
    j.check(until(lambda: not [x for x in j.left_over() if x.startswith("cronjobs/")], 30), "the timer took itself away", j.left_over())


async def set_rescued(j):
    """Somebody's rollout has broken the last pod, and the set waits for it. The right image arrives all the same."""
    j.make("statefulset/db", 5)
    j.admin("PATCH", j.path(j.target), {"spec": {"template": j.template("db", image="shop/broken:1")}}, kind="application/merge-patch+json")
    j.check(until(lambda: j.broken("db-4"), 60), "db-4 is broken", j.pods())
    time.sleep(45)
    r = await j.submit(image="shop/app:2", claim={"metric": "health", "direction": "up"})
    j.check(r["verification"] == "canary", "tried as a whole: health shows on all of its pods together", r)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and done["verdict"]["words"] == "resolved", "resolved", done)
    j.check(any("pod_replaced" in line and "db-4" in line for line in j.told), "db-4 was taken out of the way", "")
    j.check(j.settled(image="shop/app:2"), "all pods run the right image", j.pods())


async def set_theirs(j):
    """Somebody rolls out their own version while a part only waits to be shipped."""
    j.make("statefulset/db", 5)
    await j.submit(env={"CACHE_MB": "20"})
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.check(until(lambda: any("-guard" in p["metadata"]["name"] for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]), 90, 1),
            "the guard waits")
    j.admin("PATCH", j.path(j.target), {"spec": {"template": j.template("db", image="shop/app:theirs")}}, kind="application/merge-patch+json")
    began = time.time()
    j.job_was("guard", False)
    j.job_was("lift", True)
    j.check(until(lambda: j.settled(cache="300", image="shop/app:theirs"), 120), f"all pods run their version after {time.time() - began:.0f} s", j.pods())
    j.check(j.obj()["spec"]["updateStrategy"] == j.was["spec"]["updateStrategy"], "the hold is off", j.obj()["spec"]["updateStrategy"])


async def set_expires(j):
    """Nobody ships it: when its time is up it goes back. And the job that lets go does nothing while nobody has changed anything."""
    j.make("statefulset/db", 5)
    await j.submit(env={"CACHE_MB": "20"})
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.every_minute("lift", "rest")
    j.job_was("lift", False)
    j.job_was("rest", False)
    since = [x for x in j.jobs() if "-check-" not in x["pod"]]  # without the timer's trial, which ran before there was a change
    j.check(all("still has the change" in str(x["steps"]) for x in since), "because it still has the change", since)
    now = j.pods()
    j.check([n for n, p in sorted(now.items()) if p["cache"] == "20"] == ["db-4"], "the hold is still on", now)
    await j.time_is_up()
    j.job_was("back", True)
    j.as_before()
    held = await j.h.held_part(j.ref._row(j.sid)["contract_id"])
    j.check(held is None and "db-4 is back as it was" in j.ref.view(j.sid)["sentence"], "and the verdict says so", j.ref.view(j.sid)["sentence"])


async def ds_proven(j):
    """A DaemonSet: the chosen nodes first; then everything goes back, and shipping changes all of them."""
    j.make("daemonset/agent")
    r, had = await j.submit(env={"CACHE_MB": "20"}), set()
    j.soon(lambda: had.update(p["node"] for p in j.pods().values() if p["cache"] == "20" and p["node"]) or len(had) >= r["part"]["size"], lambda: None)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and done["evidence"] == "causal", "proven", done)
    j.check(had == set(r["part"]["changed"]), "the chosen nodes had the change", had)
    j.check(done["verdict"]["part"]["state"] == "back", "it does not wait there: the next pod that starts would get it too", done["verdict"]["part"])
    j.as_before()
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())
    done = await j.ref.promote(j.sid, approved_by="sam")
    j.check(done["promotion"] == "applied" and until(lambda: j.settled(cache="20"), 60), "shipped to all", done)


async def ds_node_joins(j):
    """A node joins while two others have the change. Its pod gets it too, and nobody has agreed to that."""
    j.make("daemonset/agent", pod={"tolerations": [{"key": "only-for", "operator": "Equal", "value": j.ns}]})
    j.nodes.join("late-node", [{"key": "only-for", "value": j.ns, "effect": "NoSchedule"}])
    j.of += 1
    j.check(until(lambda: j.settled(cache="300"), 60), "a node that joins before the test is one more", j.pods())
    j.before = j.pods()
    r = await j.submit(env={"CACHE_MB": "20"})
    j.soon(lambda: sum(p["cache"] == "20" and p["ready"] for p in j.pods().values()) == r["part"]["size"], lambda: j.nodes.join(
        "later-node", [{"key": "only-for", "value": j.ns, "effect": "NoSchedule"}]))
    done = await j.approve()
    j.check(done["outcome"] == "inconclusive" and "more than was agreed to: a node has joined" in done["detail"], "it ended, and said why", done)
    j.of += 1
    j.as_before()
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())


async def ds_gone(j):
    """This machine is gone while two nodes have the change."""
    j.make("daemonset/agent")
    await j.submit(env={"CACHE_MB": "20"})
    await j.abandoned(lambda: sum(p["cache"] == "20" and p["ready"] for p in j.pods().values()) == 2)
    await j.time_is_up()
    j.job_was("back", True)
    j.as_before()


async def worker_proven(j):
    """A Deployment nothing sends traffic to: never one pod more than it runs, and never two away."""
    j.make("mailer", 6)
    most, least = [0], [99]
    going = [True]

    def count():
        while going[0]:  # a new pod may be listed for an instant before the old one is marked as leaving: so what is wanted counts
            sets = j.admin("GET", f"/apis/apps/v1/namespaces/{j.ns}/replicasets").get("items") or []
            up = sum(p["ready"] for p in j.pods().values() if not p["leaving"])
            most[0], least[0] = max(most[0], up, sum(r["spec"]["replicas"] for r in sets)), min(least[0], up)
            time.sleep(0.3)

    t = threading.Thread(target=count, daemon=True)
    t.start()
    r = await j.submit(env={"CACHE_MB": "20"})
    size = r["part"]["size"]
    done = await j.approve()
    going[0] = False
    t.join(5)
    j.check(done["outcome"] == "confirmed" and done["evidence"] == "causal", "proven", done)
    j.check(size == 2 and most[0] <= 6 and least[0] >= 5, "never more than 6 pods, never fewer than 5 ready", (size, most, least))
    j.check(sum(p["cache"] == "20" for p in j.pods().values()) == size and j.obj()["spec"].get("paused") is True, "held by a pause", j.pods())
    done = await j.ref.promote(j.sid, approved_by="sam")
    j.check(done["promotion"] == "applied" and until(lambda: j.settled(cache="20"), 90), "shipped to all", done)
    j.check({k: v for k, v in j.obj()["spec"].items() if k != "template"} == {k: v for k, v in j.was["spec"].items() if k != "template"}, "the hold is off")


async def worker_theirs(j):
    """This machine is gone, and somebody deploys before the timer's time has come."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20"})
    await j.abandoned(lambda: bool(j.obj()["spec"].get("paused")))
    j.admin("PATCH", j.path(j.target), {"spec": {"template": j.template("mailer", image="shop/app:theirs")}}, kind="application/merge-patch+json")
    time.sleep(8)
    j.check(not j.settled(image="shop/app:theirs"), "their version is held up for now", j.pods())
    await j.time_is_up()
    j.job_was("back", False)
    j.job_was("lift", True, 420)
    j.check(until(lambda: j.settled(cache="300", image="shop/app:theirs"), 120), "all pods run their version", j.pods())
    j.check({k: v for k, v in j.obj()["spec"].items() if k != "template"} == {k: v for k, v in j.was["spec"].items() if k != "template"}, "the hold is off")


async def worker_gone(j):
    """This machine is gone before the part of a Deployment is even up."""
    j.make("mailer", 6)
    await j.submit(image="shop/broken:1")
    await j.abandoned(lambda: any(p["image"] == "shop/broken:1" for p in j.pods().values()))
    await j.time_is_up()
    j.job_was("back", True)
    j.as_before()


async def worker_budget(j):
    """A Deployment's rollout never asks a PodDisruptionBudget. So it is asked before each pod."""
    j.make("mailer", 12)
    path = f"/apis/policy/v1/namespaces/{j.ns}/poddisruptionbudgets"
    j.admin("POST", path, {"metadata": {"name": "mail"}, "spec": {"maxUnavailable": 2, "selector": {"matchLabels": {"app": "mailer"}}}})
    until(lambda: (j.admin("GET", f"{path}/mail").get("status") or {}).get("disruptionsAllowed") == 2, 30)
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["part"]["size"] == 2, "two pods get the change", r["part"])
    had, closed = [], [None, None]

    def close():
        j.admin("PATCH", f"{path}/mail", {"spec": {"maxUnavailable": 0}}, kind="application/merge-patch+json")
        closed[0] = time.time()
        while time.time() - closed[0] < 25:
            had.append(sum(p["cache"] == "20" for p in j.pods().values()))
            time.sleep(0.5)
        j.admin("PATCH", f"{path}/mail", {"spec": {"maxUnavailable": 2}}, kind="application/merge-patch+json")
        closed[1] = time.time()

    j.count_away()
    j.soon(lambda: any(p["cache"] == "20" for p in j.pods().values()), close)
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and all(closed), "proven", done)
    j.check(set(had) == {1}, "no second pod while the budget allowed none", had)
    j.check(j.most_away == 1, "never two away at once", j.most_away)
    await j.ref.reject(j.sid, "enough", by="sam")
    j.as_before()
    j.watching = False
    j.check(j.most_away <= 2, "on the way back no more than the budget allows", j.most_away)


async def worker_tight_budget(j):
    """The owner's own rollouts may replace three of the twelve at once, and the budget lets one go. The way back is such a rollout."""
    j.make("mailer", 12)
    path = f"/apis/policy/v1/namespaces/{j.ns}/poddisruptionbudgets"
    j.admin("POST", path, {"metadata": {"name": "mail"}, "spec": {"maxUnavailable": 1, "selector": {"matchLabels": {"app": "mailer"}}}})
    until(lambda: (j.admin("GET", f"{path}/mail").get("status") or {}).get("disruptionsAllowed") == 1, 30)
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["part"]["size"] == 1, "one pod gets the change", r["part"])
    j.count_away()
    done = await j.approve()
    j.check(done["outcome"] in ("confirmed", "inconclusive"), "there is a verdict", done)
    if (done["verdict"].get("part") or {}).get("state") == "held":
        await j.ref.reject(j.sid, "enough", by="sam")
    j.as_before()
    j.watching = False
    j.check(j.most_away == 1, "never two away at once, nor on the way back", j.most_away)


async def worker_scaled(j):
    """An autoscaler adds pods in the middle. They are shared out among the versions, and its number stays."""
    j.make("mailer", 6)
    r = await j.submit(env={"CACHE_MB": "20"})
    j.soon(lambda: bool(j.obj()["spec"].get("paused")) and sum(p["cache"] == "20" and p["ready"] for p in j.pods().values()) == r["part"]["size"],
           lambda: j.admin("PATCH", f"{j.path(j.target)}/scale", {"spec": {"replicas": 9}}, kind="application/merge-patch+json"))
    done = await j.approve()
    j.check(done["outcome"] == "inconclusive" and any(said in done["detail"] for said in (
        "more than was agreed to: it runs more pods now", "runs 9 pods now and not 6 as when the test began")), "it ended, and said why", done)
    j.of, j.was["spec"]["replicas"] = 9, 9
    j.as_before("everything else is as it was, and 9 pods stay 9")
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())


async def worker_put_back(j):
    """Somebody puts the spec back in the middle, as Argo CD does. Our mark and our pause are not theirs to know."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20"})
    j.soon(lambda: bool(j.obj()["spec"].get("paused")), j.put_back)
    done = await j.approve()
    j.check(done["outcome"] == "inconclusive" and "was put back as it was while the test ran, and not by this test" in done["detail"], "it says what happened", done)
    j.as_before()
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())
    r = await j.submit(env={"CACHE_MB": "21"})
    j.check(r["status"] == "awaiting_approval", "and the next fix is not turned away", r)


async def set_put_back_alone(j):
    """The same with nobody left on this side: only the mark is still ours, and each job knows what is its to do."""
    j.make("statefulset/db", 5)
    await j.submit(env={"CACHE_MB": "20"})
    await j.abandoned(lambda: j.pods().get("db-4", {}).get("cache") == "20" and j.pods()["db-4"]["ready"])
    j.put_back()
    j.every_minute("back", "lift")
    j.job_was("back", False)
    j.job_was("lift", False)
    j.every_minute("rest")
    j.job_was("rest", True)
    j.as_before()
    j.every_minute("end")  # what belongs to it goes with it
    j.check(until(lambda: not j.left_over(), 150), "and in the end nothing is left in the cluster", j.left_over())


async def worker_applied(j):
    """This machine is gone, and somebody applies their file: a new image and their strategy, and not a word about the pause."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20"})
    await j.abandoned(lambda: bool(j.obj()["spec"].get("paused")))
    j.check(j.kubectl("apply", "-f", j.file(CACHE_MB="300", NOTE=ODD)), "applied")
    j.check(j.obj()["spec"].get("paused") is True, "their rollout is paused by us, and they don't know", j.obj()["spec"])
    j.every_minute("back")
    j.job_was("back", False)
    j.every_minute("rest")
    j.job_was("rest", True)
    j.check(until(lambda: j.settled(cache="300", image="shop/app:theirs"), 120), "all pods run their version", j.pods())
    now = j.obj()
    j.check("paused" not in now["spec"] and now["spec"]["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}
            and P.MARK not in now["metadata"].get("annotations", {}), "the pause is off, and their strategy stays", now["spec"])


async def set_restarted(j):
    """A colleague restarts the set while the change waits to be shipped. Their restart goes to every pod, and the change to none."""
    j.make("statefulset/db", 5)
    await j.submit(env={"CACHE_MB": "20"})
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.check(until(lambda: any("-guard" in p["metadata"]["name"] for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]), 90, 1), "the guard waits")
    j.kubectl("rollout", "restart", "statefulset/db")
    j.job_was("guard", False)  # its last step: who had set which field before is not true any more
    j.check(until(lambda: j.settled(cache="300") and all(p["uid"] != j.before[n]["uid"] for n, p in j.pods().items()), 200), "all pods restarted, none has the change", j.pods())
    now = j.obj()
    j.check(P.MARK not in now["metadata"].get("annotations", {}) and now["spec"]["updateStrategy"] == j.was["spec"]["updateStrategy"], "nothing holds it", now["spec"])
    j.check("kubectl.kubernetes.io/restartedAt" in now["spec"]["template"]["metadata"].get("annotations", {}), "their restart is still in it")
    j.check(until(lambda: not j.left_over(), 420), "nothing is left in the cluster", j.left_over())


async def worker_new_image(j):
    """A colleague's pipeline sets another image in the middle of the test."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20", "MORE": "1"})
    j.soon(lambda: bool(j.obj()["spec"].get("paused")), lambda: j.kubectl("set", "image", "deployment/mailer", "app=shop/app:theirs"))
    done = await j.approve()
    j.check(done["outcome"] == "inconclusive" and "was changed by something else while the test ran" in done["detail"], "it says what happened", done)
    j.check(until(lambda: j.settled(cache="300", image="shop/app:theirs"), 120), "all pods run their image, none has the change", j.pods())
    now = j.obj()["spec"]
    j.check(now["template"]["spec"]["containers"][0]["env"] == j.was["spec"]["template"]["spec"]["containers"][0]["env"] and "paused" not in now
            and now["strategy"] == j.was["spec"]["strategy"], "nothing else is different", now)
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())


async def worker_next_image(j):
    """While the change waits, a pipeline applies the next version from its file, which has never heard of that setting."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20"})
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.check(until(lambda: any("-guard" in p["metadata"]["name"] for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]), 90, 1), "the guard waits")
    j.check(j.kubectl("apply", "-f", j.file(NOTE=ODD)), "applied")
    env = {e["name"]: e["value"] for e in j.obj()["spec"]["template"]["spec"]["containers"][0]["env"]}
    j.told.append(f"      right after it: CACHE_MB={env.get('CACHE_MB')}")
    j.check(until(lambda: j.settled(cache="300", image="shop/app:theirs"), 420, 2), "all pods run their image, none has the change", j.pods())
    now = j.obj()["spec"]
    j.check("paused" not in now and now["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}, "nothing holds it", now)
    j.check(until(lambda: P.MARK not in j.obj()["metadata"].get("annotations", {}), 300, 2), "within minutes the mark is off, too")
    j.check(until(lambda: not j.left_over(), 60), "nothing is left in the cluster", j.left_over())


async def worker_same_file(j):
    """A colleague applies a file with the very change while it waits, and nothing else is new. It is theirs now, and stays."""
    j.make("mailer", 6)
    await j.submit(env={"CACHE_MB": "20"})
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.check(j.kubectl("apply", "-f", j.file("shop/app:1", CACHE_MB="20", NOTE=ODD)), "applied")
    j.every_minute("back")
    j.job_was("back", False)
    j.every_minute("rest")
    j.job_was("rest", True)
    j.check(until(lambda: j.settled(cache="20", image="shop/app:1"), 120), "all pods have the change", j.pods())
    await j.h.held_part(j.ref._row(j.sid)["contract_id"])
    j.told.append(f"  {j.ref.view(j.sid)['sentence']}")
    j.check("has the change in it by now" in j.ref.view(j.sid)["sentence"], "and the verdict says so", j.ref.view(j.sid)["sentence"])


async def worker_from_file(j):
    """It is deployed from a file that names the setting. It helped, so a colleague puts it into the file and deploys, with the next
    image as with every deploy of theirs. What stands there then is what their file says, and nobody takes it out again."""
    j.make("mailer", 6, applied="file")
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["part"]["stays"] is True, "it may wait for an hour", r["part"])
    done = await j.approve()
    if not j.check((done["verdict"].get("part") or {}).get("state") == "held", "proven and held", done):
        return
    j.check(until(lambda: any("-guard" in p["metadata"]["name"] for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]), 90, 1), "the guard waits")
    j.check(j.pipeline("shop/app:3", cache="20", server_side=False), "their next version is applied, with the change in it")
    j.job_was("guard", False)
    j.check(until(lambda: j.settled(cache="20", image="shop/app:3"), 300, 2), "all pods run it, with the change", j.pods())
    j.check(until(lambda: P.MARK not in j.obj()["metadata"].get("annotations", {}), 300, 2), "within minutes the mark is off")
    now = j.obj()["spec"]
    j.check("paused" not in now and now["strategy"] == j.was["spec"]["strategy"], "nothing holds it", now)
    j.check(j.settled(cache="20", image="shop/app:3"), "and the change is still in it", j.pods())
    j.check(until(lambda: not j.left_over(), 60), "nothing is left in the cluster", j.left_over())
    await j.h.held_part(j.ref._row(j.sid)["contract_id"])
    j.told.append(f"  {j.ref.view(j.sid)['sentence']}")
    j.check("has the change in it by now" in j.ref.view(j.sid)["sentence"], "and the verdict says so", j.ref.view(j.sid)["sentence"])


async def set_server_side(j):
    """Their pipeline applies on the server's side. A test of another image goes back, and then their next version must get through."""
    j.make("statefulset/db", 5, applied="server side")
    before = {(m["manager"], m["operation"]) for m in j.was["metadata"].get("managedFields") or [] if not m.get("subresource")}
    r = await j.submit(image="shop/app:2")
    j.check(r["part"]["stays"] is False, "there it would go back at once, too, when it helps", r["part"])
    done = await j.approve()
    j.check(done["outcome"] in ("refuted", "inconclusive"), "not proven", done)
    j.as_before()
    now = {(m["manager"], m["operation"]) for m in j.obj()["metadata"].get("managedFields") or [] if not m.get("subresource")}
    j.told.append(f"  who has set its fields: before {sorted(before)}, now {sorted(now)}")
    j.check(j.pipeline("shop/app:3"), "their next version gets through")
    j.check(until(lambda: j.settled(cache="300", image="shop/app:3"), 120), "and runs on all pods", j.pods())
    await j.submit(image="shop/app:4")  # the same once more, and this time the jobs in the cluster have to do it
    await j.abandoned(lambda: j.pods().get("db-4", {}).get("image") == "shop/app:4" and j.pods()["db-4"]["ready"])
    j.every_minute("back")
    j.job_was("back", True)
    j.check(until(lambda: j.settled(cache="300", image="shop/app:3"), 120), "it went back without us", j.pods())
    j.check(j.pipeline("shop/app:5"), "their next version gets through again")
    j.check(until(lambda: j.settled(cache="300", image="shop/app:5"), 120), "and runs on all pods", j.pods())


async def set_no_image(j):
    """The machines of this namespace can't get kubectl's image. Then no timer of ours will ever run there, and nobody may rely on it."""
    j.make("statefulset/db", 5)
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["part"]["back_alone"] is True, "beforehand nothing speaks against the timer", r["part"])
    j.nodes.no_image.add(j.ns)
    try:
        await j.approve()
        said = "it started"
    except Refused as exc:
        said = str(exc)
    j.told.append(f"  {said}")
    j.check("can't be pulled there" in said and said.endswith("Nothing was started, and the fix still waits"), "it is not started", said)
    j.as_before()
    j.check(until(lambda: not j.left_over(), 30), "nothing is left in the cluster", j.left_over())
    view = j.ref.view(j.sid)
    j.check(view["outcome"] == "awaiting_approval" and "leave this computer on until the test is over (" in view["sentence"],
            "the next approval says how it is here", view["sentence"])
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and done["verdict"]["part"]["state"] == "back", "with that yes it is tested, and goes back", done)
    j.as_before()
    j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())


async def set_deleted(j):
    """Somebody deletes the workload while it is tested, and makes it again."""
    for again in (False, True):
        j.make("statefulset/db", 5)
        await j.submit(env={"CACHE_MB": "20"})

        def delete():
            j.deleted = time.time()
            j.admin("DELETE", j.path(j.target))
            if again:
                until(lambda: not j.admin.get(j.path(j.target)), 30)
                j.admin("POST", j.path(j.target).rsplit("/", 1)[0], {"metadata": {"name": "db", "labels": {"app": "db"}}, "spec": j.was["spec"]})

        j.soon(lambda: j.pods().get("db-4", {}).get("cache") == "20" and j.pods()["db-4"]["ready"], delete)
        done = await j.approve()
        j.check(time.time() - j.deleted < 45, "it ended soon after", time.time() - j.deleted)
        j.check(done["outcome"] == "inconclusive" and "was deleted " in done["detail"] and "while the test ran" in done["detail"], "it says what happened", done)
        j.check(not j.left_over(), "nothing is left in the cluster", j.left_over())
        j.told.append(f"  {j.ref.view(j.sid)['sentence']}")
        if again:
            j.check(P.MARK not in (j.obj()["metadata"].get("annotations") or {}) and j.obj()["spec"] == j.was["spec"], "the new one is theirs")
        elif j.admin.get(j.path(j.target)):
            j.admin("DELETE", j.path(j.target))
        until(lambda: not j.pods() or again, 60)


async def set_parallel(j):
    """A set that replaces its pods without waiting for each other. A database in it must not lose two at once."""
    j.make("statefulset/db", 9, podManagementPolicy="Parallel")
    r = await j.submit(env={"CACHE_MB": "20"})
    j.told.append(f"  {r['part']['size']} of 9 pods get the change, {r['part']['beside']} restart as they are")
    j.count_away()
    done = await j.approve()
    j.check(done["outcome"] == "confirmed", "proven", done)
    j.check(sum(p["cache"] == "20" for p in j.pods().values()) == r["part"]["size"], "as many as agreed have it", j.pods())
    await j.ref.reject(j.sid, "enough", by="sam")
    j.as_before()
    j.watching = False
    j.check(j.most_away == 1, "never two away at once, there and back", j.most_away)


async def names(j):
    """How Kubernetes names pods, long names cut off: each pod is known as its own workload's, and as nobody else's."""
    long = "payments-reconciliation-worker-eu-central-production-canary-blue"
    targets = [f"{kind}{long[:n].rstrip('-')}" for kind in ("", "statefulset/s", "daemonset/d") for n in (3, 30, 44, 46, 47, 50, 55, 60)]
    targets = list(dict.fromkeys(t for t in targets if len(kinds.plain(t)) <= (52 if t.startswith("statefulset/") else 63)))
    for t in targets:
        kind, name = kinds.split(t)
        label = f"w{targets.index(t)}"
        body = {"metadata": {"name": name}, "spec": {"selector": {"matchLabels": {"app": label}}, "template": j.template(label),
                                                     **({} if kind == "daemonset" else {"replicas": 1}), **({"serviceName": "x"} if kind == "statefulset" else {})}}
        j.admin("POST", j.path(t).rsplit("/", 1)[0], body)

    def pods():
        out = {}
        for p in j.admin("GET", f"/api/v1/namespaces/{j.ns}/pods")["items"]:
            out.setdefault(targets[int(p["metadata"]["labels"]["app"][1:])], []).append(p["metadata"]["name"])
        return out

    j.check(until(lambda: len(pods()) == len(targets), 60), "every workload has its pods", pods())
    for t, made in pods().items():
        for pod in made:
            whose = [other for other in targets if re.fullmatch(kinds.pod_names(other), pod)]
            j.check(whose == [t], f"{pod} is of {t}", whose)


async def no_eviction(j):
    """An account that may delete pods, and not evict them: then no PodDisruptionBudget would be asked."""
    j.make("statefulset/db", 5)
    j.admin("POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{j.ns}/roles", {"metadata": {"name": "most"}, "rules": [
        {"apiGroups": ["", "apps", "batch", "policy", "autoscaling", "rbac.authorization.k8s.io"], "resources": ["*"], "verbs": ["get", "list", "watch"]},
        {"apiGroups": ["", "apps", "batch"], "resources": ["pods", "statefulsets", "cronjobs", "jobs", "configmaps", "serviceaccounts"], "verbs": ["*"]}]})
    j.admin("POST", f"/apis/rbac.authorization.k8s.io/v1/namespaces/{j.ns}/rolebindings", {
        "metadata": {"name": "kim"}, "subjects": [{"kind": "User", "name": "kim", "apiGroup": "rbac.authorization.k8s.io"}],
        "roleRef": {"kind": "Role", "name": "most", "apiGroup": "rbac.authorization.k8s.io"}})
    try:
        await K8sDeploymentExecutor.on(j.plane.client("kim")).plan_part(j.ns, j.target, 1)
        j.check(False, "it was to be refused")
    except P.WontStick as exc:
        j.check(f"your account may not create pods/eviction in {j.ns}" in str(exc), "refused, with the right that is missing", exc)
    j.check((await j.ex.plan_part(j.ns, j.target, 1)).size == 1, "and who may do it is not refused")


async def budget(j):
    """A PodDisruptionBudget says no for a while."""
    j.make("statefulset/db", 5)
    path = f"/apis/policy/v1/namespaces/{j.ns}/poddisruptionbudgets"
    j.admin("POST", path, {"metadata": {"name": "db"}, "spec": {"maxUnavailable": 1, "selector": {"matchLabels": {"app": "db"}}}})
    until(lambda: (j.admin("GET", f"{path}/db").get("status") or {}).get("disruptionsAllowed") == 1, 30)
    await j.submit(env={"CACHE_MB": "20"})
    asked, evict = [], j.ex._core.create_namespaced_pod_eviction

    def counted(*args, **kw):
        try:
            out = evict(*args, **kw)
            asked.append("went")
            return out
        except Exception as exc:
            asked.append(getattr(exc, "status", None))
            raise

    j.ex._core.create_namespaced_pod_eviction = counted

    def strict():
        until(lambda: j.pods().get("db-4", {}).get("cache") == "20", 60)
        j.admin("PATCH", f"{path}/db", {"spec": {"maxUnavailable": 0}}, kind="application/merge-patch+json")
        time.sleep(25)
        j.admin("PATCH", f"{path}/db", {"spec": {"maxUnavailable": 1}}, kind="application/merge-patch+json")

    threading.Thread(target=strict, daemon=True).start()
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and 429 in asked and asked.count("went") == 2, "it was asked, waited, and went on", asked)
    j.told.append(f"  asked: {asked}")
    await j.ref.reject(j.sid, "enough", by="sam")
    j.as_before()


async def single(j):
    """One pod: changed as a whole. A change that does nothing is not an improvement, though its pod has just started."""
    j.make("statefulset/db", 1)
    time.sleep(100)  # it has run for longer than the test takes
    r = await j.submit(env={"LOG": "1"})
    j.check(r["verification"] == "canary" and "single pod" in r["reason"], "tried as a whole", r)
    done = await j.approve()
    j.check(done["outcome"] == "refuted", "not improved", done)
    j.as_before()
    await j.submit(env={"CACHE_MB": "20"})  # its pod has only just been put back: the test waits until it reads something
    done = await j.approve()
    j.check(done["outcome"] == "confirmed" and done["verdict"]["words"] == "improved", "improved, and not called proven", done)


async def refused(j):
    """Where a change would not last, nothing is written."""
    j.make("statefulset/db", 3)
    scaler = {"metadata": {"name": "db"}, "spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "StatefulSet", "name": "db"},
                                                   "minReplicas": 3, "maxReplicas": 9}}
    j.admin("POST", f"/apis/autoscaling/v2/namespaces/{j.ns}/horizontalpodautoscalers", scaler)
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["status"] == "blocked" and "autoscaler db" in r["reason"], "the autoscaler is named", r)
    j.admin("DELETE", f"/apis/autoscaling/v2/namespaces/{j.ns}/horizontalpodautoscalers/db")
    owner = j.admin("POST", f"/api/v1/namespaces/{j.ns}/configmaps", {"metadata": {"name": "boss"}})
    j.admin("PATCH", j.path(j.target), {"metadata": {"ownerReferences": [{"apiVersion": "v1", "kind": "ConfigMap", "name": "boss",
                                                                          "uid": owner["metadata"]["uid"], "controller": True}]}},
            kind="application/merge-patch+json")
    r = await j.submit(env={"CACHE_MB": "20"})
    j.check(r["status"] == "blocked" and f"belongs to ConfigMap {j.ns}/boss" in r["reason"], "its owner is named", r)
    j.check(j.pods() == j.before and j.obj()["spec"] == j.was["spec"], "nothing was touched")


async def try_timer(j):
    """`sniffdog try`: a new image breaks the last pod of a set and nobody looks after it. The timer in the cluster does."""
    j.make("statefulset/db", 5)
    j.sniffdog("try", "--detach", "--for", "1m", "--", "kubectl", "-n", j.ns, "set", "image", "statefulset/db", "app=shop/broken:1")
    j.check(until(lambda: j.broken("db-4"), 60), "db-4 is broken", j.pods())
    done = until(lambda: next((x for x in j.jobs() if x["pod"].startswith("sniffdog-undo-") and not {"check", "free"} & set(x["pod"].split("-"))), None), 260, 1.0)
    j.went(done, "undo", True)
    j.as_before()
    j.check(until(lambda: not [x for x in j.left_over() if x.startswith("cronjobs/")], 30), "the timer took itself away", j.left_over())
    said = j.sniffdog("try")
    j.check("reverted at the deadline" in said, "and the list of changes says so", said)


async def try_undo(j):
    """`sniffdog try undo` by hand, while the last pod of the set is broken."""
    j.make("statefulset/db", 5)
    j.sniffdog("try", "--detach", "--for", "10m", "--", "kubectl", "-n", j.ns, "set", "image", "statefulset/db", "app=shop/broken:1")
    j.check(until(lambda: j.broken("db-4"), 60), "db-4 is broken", j.pods())
    j.sniffdog("try", "undo")
    j.as_before()
    j.check(until(lambda: not j.left_over(), 30), "nothing is left in the cluster", j.left_over())


async def try_daemonset(j):
    """`sniffdog try` on a DaemonSet: every node gets the change, and all of them go back when the time is up."""
    j.make("daemonset/agent")
    j.sniffdog("try", "--detach", "--for", "1m", "--", "kubectl", "-n", j.ns, "set", "env", "daemonset/agent", "CACHE_MB=20")
    j.check(until(lambda: any(p["cache"] == "20" for p in j.pods().values()), 60), "the change goes out", j.pods())
    done = until(lambda: next((x for x in j.jobs() if x["pod"].startswith("sniffdog-undo-") and not {"check", "free"} & set(x["pod"].split("-"))), None), 260, 1.0)
    j.went(done, "undo", True)
    j.as_before()


JOURNEYS = [set_proven, set_idle, set_broken, set_gone_broken, set_theirs, set_expires, set_deleted, set_put_back_alone, set_restarted,
            set_server_side, set_no_image, set_parallel, ds_proven, ds_gone, ds_node_joins, worker_proven, worker_theirs, worker_gone,
            worker_budget, worker_tight_budget, worker_scaled, worker_put_back, worker_applied, worker_new_image, worker_next_image,
            worker_same_file, worker_from_file, budget, single, refused, no_eviction, names, set_rescued, try_timer, try_undo,
            try_daemonset]


USERS = {"admin": ("admin", "system:masters"), "sam": ("sam", ""), "kim": ("kim", "")}


def main():
    version = sys.argv[1] if len(sys.argv) > 1 else "v1.34.1"
    wanted = [f for f in JOURNEYS if not sys.argv[2:] or f.__name__ in sys.argv[2:]]
    plane = Plane(version, USERS)
    admin = Api(plane.client("admin"))
    try:
        if not until(lambda: admin("GET", "/api/v1/namespaces/kube-system"), 120):
            print(open(f"{plane.dir}/api.log").read()[-1500:])
            sys.exit("the API server did not start")
        until(lambda: admin.get("/apis/rbac.authorization.k8s.io/v1/clusterroles/admin").get("rules"), 60)
        world = World()
        prom, nodes = prometheus(world, 19090), Nodes(plane, admin, world)
        nodes.start()
        print(f"Kubernetes {admin('GET', '/version')['gitVersion']}, {len(wanted)} journeys", flush=True)
        results, lock, places = {}, threading.Lock(), threading.Semaphore(int(os.environ.get("AT_ONCE", "8")))

        def go(fn):
            with places:
                began, j = time.time(), Journey(fn.__name__, plane, admin, prom, world, nodes)
                try:
                    asyncio.run(fn(j))
                except BaseException as exc:  # noqa: BLE001
                    j.wrong.append(f"{type(exc).__name__}: {exc}")
                    j.told.append(traceback.format_exc()[-1500:])
                with lock:
                    results[fn.__name__] = j.wrong
                    print(f"\n── {fn.__name__}: {(fn.__doc__ or '').strip()} ({time.time() - began:.0f} s)\n" + "\n".join(j.told), flush=True)

        threads = [threading.Thread(target=go, args=(fn,)) for fn in wanted]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wrong = {k: v for k, v in results.items() if v}
        print(f"\n{'ALL RIGHT' if not wrong else 'WRONG'}: {len(results) - len(wrong)} of {len(results)} journeys on {version}")
        print(json.dumps(wrong, indent=1) if wrong else "")
        return bool(wrong)
    finally:
        plane.stop()


if __name__ == "__main__":
    os._exit(main())
