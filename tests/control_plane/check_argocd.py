"""Our Git hook against a real Argo CD (its controller, repo server and Redis, as processes) on a real control plane:
python tests/control_plane/check_argocd.py [Kubernetes version] [Argo CD version]

Needs Linux, root, git, openssl and the internet. One repository serves two applications, as is usual. What is asked: does a tested
change stay live until Git has it, do other people's commits still arrive, and is everything as it was in every ending."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

from check_sandbox import WRONG, check, part  # noqa: E402
from plane import Api, Plane, fetch, until  # noqa: E402

APPS = "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/web"
WEB = "/apis/apps/v1/namespaces/shop/deployments/web"
MERGE, STRATEGIC = "application/merge-patch+json", "application/strategic-merge-patch+json"
PAUSE = "registry.k8s.io/pause:"


def sh(*args, cwd=None, env=None):
    r = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if r.returncode:
        print("   !", " ".join(args)[:150], r.stderr[-300:], flush=True)
    return r.stdout.strip()


def argo_cd(plane, api, version):
    """Argo CD's own programs beside the control plane."""
    import yaml

    if not shutil.which("redis-server"):
        sh("bash", "-c", "apt-get update -qq && apt-get install -y -qq redis-server")
    raw = f"https://raw.githubusercontent.com/argoproj/argo-cd/{version}"

    def text(path):
        return urllib.request.urlopen(f"{raw}/{path}", timeout=60).read()

    for f in ("application", "appproject", "applicationset"):
        api("POST", "/apis/apiextensions.k8s.io/v1/customresourcedefinitions", yaml.safe_load(text(f"manifests/crds/{f}-crd.yaml")))
    for ns in ("argocd", "shop"):
        api("POST", "/api/v1/namespaces", {"metadata": {"name": ns}})
    part_of = {"app.kubernetes.io/part-of": "argocd"}
    for name in ("cm", "rbac-cm", "tls-certs-cm", "ssh-known-hosts-cm", "gpg-keys-cm", "cmd-params-cm"):
        api("POST", "/api/v1/namespaces/argocd/configmaps", {"metadata": {"name": f"argocd-{name}", "labels": part_of}, "data": {}})
    api("POST", "/api/v1/namespaces/argocd/secrets", {"metadata": {"name": "argocd-secret", "labels": part_of}, "stringData": {
        "server.secretkey": "x" * 32, "admin.password": "x", "admin.passwordMtime": "2026-01-01T00:00:00Z"}})
    until(lambda: api("GET", "/apis/argoproj.io/v1alpha1/namespaces/argocd/appprojects"), 30)
    api("POST", "/apis/argoproj.io/v1alpha1/namespaces/argocd/appprojects", {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "AppProject", "metadata": {"name": "default"}, "spec": {
            "sourceRepos": ["*"], "destinations": [{"server": "*", "namespace": "*"}], "clusterResourceWhitelist": [{"group": "*", "kind": "*"}]}})
    binary = fetch(f"https://github.com/argoproj/argo-cd/releases/download/{version}/argocd-linux-amd64", f"/tmp/bin/argocd-{version}")
    home = tempfile.mkdtemp(prefix="argo-")
    for helper in ("git-verify-wrapper.sh", "gpg-wrapper.sh"):  # its image has them in the PATH
        with open(f"{home}/{helper}", "wb") as f:
            f.write(text(f"hack/{helper}"))
        os.chmod(f"{home}/{helper}", 0o755)
    for d in ("tls", "ssh", "gpg"):
        os.makedirs(f"{home}/{d}")
    open(f"{home}/ssh/ssh_known_hosts", "w").close()
    env = {**os.environ, "KUBECONFIG": plane.configs["root"], "ARGOCD_FAKE_IN_CLUSTER": "true", "ARGOCD_GPG_ENABLED": "false", "HOME": home,
           "HOSTNAME": "argocd-application-controller-0", "ARGOCD_TLS_DATA_PATH": f"{home}/tls", "ARGOCD_SSH_DATA_PATH": f"{home}/ssh",
           "ARGOCD_GNUPGHOME": f"{home}/gpg", "ARGOCD_NAMESPACE": "argocd", "PATH": f"{home}:{os.environ['PATH']}"}
    for where in (env, None):
        sh("git", "config", "--global", "--add", "safe.directory", "*", env=where)

    def start(name, *cmd, **more):
        plane.procs.append(subprocess.Popen(cmd, env={**env, **more}, stdout=open(f"{home}/{name}.log", "w"), stderr=subprocess.STDOUT,
                                            start_new_session=True))

    start("redis", "redis-server", "--port", "6399", "--save", "", "--appendonly", "no")
    start("repo", binary, "--port", "8181", "--metrics-port", "8184", "--redis", "localhost:6399", "--loglevel", "warn",
          ARGOCD_BINARY_NAME="argocd-repo-server")
    time.sleep(4)
    start("controller", binary, "--redis", "localhost:6399", "--repo-server", "localhost:8181", "--app-resync", "3600", "--loglevel", "warn",
          "-n", "argocd", "--metrics-port", "8182", ARGOCD_BINARY_NAME="argocd-application-controller")
    return home


class Repository:
    """One for two applications."""

    def __init__(self, at):
        self.bare, self.seed = f"{at}/deploy.git", f"{at}/seed"
        sh("git", "init", "-q", "--bare", "-b", "main", self.bare)
        sh("git", "clone", "-q", self.bare, self.seed)
        self.web = {"memory": "512Mi", "image": "3.9", "replicas": 2, "env": {"MODE": "a"}}
        self.commit("seed")

    def commit(self, message, **web):
        """Change the workload in Git, or, with nothing named, the other application."""
        self.web.update(web)
        for d in ("web", "other"):
            os.makedirs(f"{self.seed}/apps/{d}", exist_ok=True)
        env = "".join(f"\n            - name: {k}\n              value: \"{v}\"" for k, v in self.web["env"].items())
        with open(f"{self.seed}/apps/web/web.yaml", "w") as f:
            f.write(f"""# the shop's front
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
spec:
  replicas: {self.web['replicas']}
  selector:
    matchLabels: {{app: web}}
  template:
    metadata:
      labels: {{app: web}}
    spec:
      containers:
        - name: side
          image: {PAUSE}3.9
          resources:
            limits:
              memory: 64Mi
        - name: app
          image: {PAUSE}{self.web['image']}
          env:{env}
          resources:
            limits:
              memory: {self.web['memory']}  # raised last year
""")
        with open(f"{self.seed}/apps/other/note.txt", "a") as f:
            f.write(message + "\n")
        self.push(message)

    def push(self, message):
        sh("git", "add", ".", cwd=self.seed)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message, cwd=self.seed)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.seed)

    def merge(self, branch, **web):
        """What the hosting service does with a pull request: one commit of its own. ``web``: what it changes, for the commits after it."""
        sh("git", "fetch", "-q", "origin", branch, cwd=self.seed)
        sh("git", "checkout", "-q", "FETCH_HEAD", "--", "apps/web", cwd=self.seed)
        self.push(f"Merge {branch}")
        self.web.update(web)


def main():
    version, argo_version = (sys.argv[1:] + ["v1.38.0"])[0], (sys.argv[1:] + ["", "v3.6.7"])[1] or "v3.6.7"
    began = time.time()
    plane = Plane(version, {"root": ("root", "system:masters")}, port=16443)
    api = Api(plane.client("root"))
    assert until(lambda: api("GET", "/api/v1/namespaces/default"), 60), "the API server did not start"
    home = argo_cd(plane, api, argo_version)
    os.environ.update(KUBECONFIG=plane.configs["root"], SNIFFDOG_HOME=tempfile.mkdtemp(prefix="home-"))
    repo = Repository(tempfile.mkdtemp(prefix="git-"))

    from kubernetes import client

    from backend.harness import Evidence, FixHarness, FixMemory, Outcome, gitops
    from backend.harness.contract import (
        Action,
        ActionKind,
        Comparator,
        ContainerPatch,
        Expectation,
        FixContract,
    )
    from backend.harness.executors import K8sDeploymentExecutor

    def app():
        return api("GET", APPS)

    def live():
        spec = api("GET", WEB)["spec"]
        c = next(c for c in spec["template"]["spec"]["containers"] if c["name"] == "app")
        return {"memory": ((c.get("resources") or {}).get("limits") or {}).get("memory"), "image": c["image"].split(":")[1],
                "replicas": spec["replicas"], "env": {e["name"]: e.get("value") for e in c.get("env") or []}, "ready": spec.get("minReadySeconds", 0)}

    def look(rest=8):
        """Argo CD looks into Git now, and does what it does."""
        api("PATCH", APPS, {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "normal"}}}, MERGE)
        until(lambda: "argocd.argoproj.io/refresh" not in (app()["metadata"].get("annotations") or {}), 40)
        time.sleep(rest)
        return live()

    def rules():
        return [e for r in app()["spec"].get("ignoreDifferences") or [] for e in r["jqPathExpressions"]]

    api("POST", "/apis/argoproj.io/v1alpha1/namespaces/argocd/applications", {
        "apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "metadata": {"name": "web"}, "spec": {
            "project": "default", "source": {"repoURL": f"file://{repo.bare}", "path": "apps/web", "targetRevision": "main"},
            "destination": {"server": "https://kubernetes.default.svc", "namespace": "shop"}, "syncPolicy": {"automated": {"selfHeal": True}}}})
    if not until(lambda: ((app().get("status") or {}).get("sync") or {}).get("status") == "Synced" and live(), 90, 1):
        print(json.dumps(app().get("status"))[:1500], *(open(f"{home}/{n}.log").read()[-2000:] for n in ("repo", "controller")), sep="\n")
        raise SystemExit("Argo CD did not get the application in sync")
    was = app()["spec"]
    print(f"Kubernetes {version}, Argo CD {argo_version}, ready after {time.time() - began:.0f} s", flush=True)

    memory, ex = FixMemory(), K8sDeploymentExecutor.on(plane.client("root"))
    config = gitops.GitOpsConfig(repo=repo.bare, workloads={"shop/*": gitops.WorkloadSource(file="apps/{deployment}/{deployment}.yaml")})
    argo = gitops.ArgoCD(client.CustomObjectsApi(plane.client("root")), client.AppsV1Api(plane.client("root")))
    hook = gitops.GitOpsHook(config, memory, ex, argo=argo)  # no token for a hosting service
    h = FixHarness(memory, [], None, ex)
    h.hooks.append(hook)

    def run(coro):
        return asyncio.run(coro)

    def begin(fix, **action):
        c = FixContract(id=fix, incident_id=fix, entity_id="svc:web", failure_type="oom", hypothesis="too small", confidence=0.9,
                        actions=[Action(namespace="shop", target="web", **action)],
                        expectations=[Expectation(metric="memory_usage", comparator=Comparator.DROP_PCT, value=10, within_seconds=60)])
        memory.add_proposed(c)
        assert memory.claim(fix, "sam")
        said = run(hook.before_apply(c))
        assert said is None, said
        return c

    def ship(c):
        """The change on the workload, by our own executor."""
        res = run(ex.apply(c.actions[0], run(ex.snapshot(c.actions[0]))))
        assert res.ok, res.detail

    def prove(c):
        h._record(c, Outcome.CONFIRMED, Evidence.CAUSAL, "proven", approved_by="sam")
        return run(hook.after_verdict(c, Outcome.CONFIRMED, Evidence.CAUSAL, "proven"))["content"]

    more = {"kind": ActionKind.PATCH_MEMORY_LIMIT, "params": {"increase_pct": 25, "container": "app"}}

    def alone():
        """1. what Argo CD does with a live change when nobody asks it for anything"""
        api("PATCH", WEB, {"spec": {"replicas": 5}}, MERGE)
        time.sleep(10)
        check("it is put back within seconds", live()["replicas"] == 2, live())
        # what Sniffdog did until version 0.4
        api("PATCH", APPS, {"spec": {"syncPolicy": {"automated": {"selfHeal": False}}}}, MERGE)
        api("PATCH", WEB, {"spec": {"replicas": 5}}, MERGE)
        time.sleep(8)
        stayed = live()["replicas"]
        repo.commit("somebody changes the other application")
        after = look()["replicas"]
        api("PATCH", APPS, {"spec": {"syncPolicy": {"automated": {"selfHeal": True}}}}, MERGE)
        print(f"   with self-heal off: {stayed} pods, and {after} after a commit for another application", flush=True)

    def tested():
        """2. while it is tested"""
        c = begin("fc_memory", **more)
        ship(c)
        hold = {"minReadySeconds": 500, "progressDeadlineSeconds": 900, "paused": True,  # what a test on a part of the pods writes beside it
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1}}}
        before = {k: api("GET", WEB)["spec"].get(k) for k in hold}
        api("PATCH", WEB, {"spec": hold}, MERGE)
        time.sleep(10)

        def held():
            return {k: api("GET", WEB)["spec"].get(k) for k in hold} == hold

        check("the change and what the test writes stay", live()["memory"] == "640Mi" and held(), live())
        repo.commit("a hotfix for the same workload", image="3.10")
        now = look()
        check("somebody's hotfix arrives in the middle of it, and both still stay", (now["memory"], now["image"]) == ("640Mi", "3.10") and held(), now)
        api("PATCH", WEB, {"spec": before}, MERGE)
        return c

    def waiting(c):
        """3. proven, live, and not in Git"""
        print("  ", prove(c))
        now = look()
        check("the hotfix and the tested value stay", (now["memory"], now["image"]) == ("640Mi", "3.10"), now)
        check("one field is left alone, nothing else", all('.resources.limits' in e for e in rules()), rules())
        repo.commit("the other application again")
        now = look()
        check("a commit for another application changes nothing", now["memory"] == "640Mi", now)
        api("PATCH", WEB, {"spec": {"replicas": 5}}, MERGE)
        time.sleep(10)
        check("self-heal still works for everything else", live()["replicas"] == 2, live())
        check("until it is merged there is nothing to do", run(hook.sync()) == [])
        print("   on the branch:", sh("git", "log", "-1", "--format=%b", "sniffdog/fix/fc_memory", cwd=repo.bare).replace("\n", " | ")[-330:])
        repo.merge("sniffdog/fix/fc_memory", memory="640Mi")
        done = run(hook.sync())
        time.sleep(8)
        check("merged: the rule goes, and nothing moves", done and done[0]["state"] == "merged" and not rules() and live()["memory"] == "640Mi",
              (done, live()))
        check("the application is as it was before", app()["spec"] == was, app()["spec"])

    def closed():
        """4. closed without merging"""
        c = begin("fc_closed", **more)
        ship(c)
        prove(c)
        now = look()
        check("it is live", now["memory"] == "800Mi", now)
        sh("git", "branch", "-D", "sniffdog/fix/fc_closed", cwd=repo.bare)
        done = run(hook.sync())
        time.sleep(10)
        check("its branch is gone: said, and Git's value is back", done and done[0]["state"] == "closed" and live()["memory"] == "640Mi", (done, live()))

    def dead():
        """5. our process dies in the middle of a test"""
        c = begin("fc_dead", **more)
        ship(c)
        time.sleep(8)
        now = live()
        again = FixHarness(memory, [], None, ex)
        again.hooks.append(hook)
        run(again.recover_inflight())
        time.sleep(10)
        check("the next start ends the rule, and Git's value is back", now["memory"] == "800Mi" and live()["memory"] == "640Mi" and not rules(), (now, live()))

    def nobody():
        """6. nobody comes back"""
        c = begin("fc_nobody", **more)
        ship(c)
        prove(c)
        end = time.time() + 45
        argo.hold("web", c.id, "shop", "web", gitops.leave_alone(c, "app", end), end)
        repo.commit("another number in Git meanwhile", memory="700Mi")
        now = look()
        check("so long another number in Git waits, and no limit is lost", now["memory"] == "800Mi", now)
        time.sleep(max(0.0, end - time.time()) + 2)
        now = look()
        check("then Git counts again by itself", now["memory"] == "700Mi", now)
        said = gitops.still_held(plane.client("root"))
        check("the first screen says what is still there", len(said) == 1 and "shop/web" in said[0], said)
        gitops.UNTIL_MERGED, h_ = gitops.UNTIL_MERGED, argo.holds(app())
        api("PATCH", APPS, {"metadata": {"annotations": {gitops.HOLDS: json.dumps({k: {**v, "until": "2026-01-01T00:00Z"} for k, v in h_.items()})}}}, MERGE)
        check("and anybody's next sync takes it away", [d["contract_id"] for d in gitops.tidy(argo)] == ["fc_nobody"] and app()["spec"] == was, app()["spec"])

    def others():
        """7. every other kind of change that can be written into Git, each with a commit for the same workload on top"""
        images = iter(["3.9", "3.10"] * 9)
        for name, action, key, want in (
                ("the number of pods", {"kind": ActionKind.SCALE_DEPLOYMENT, "params": {"replicas": 4}}, "replicas", 4),
                ("a new variable", {"kind": ActionKind.PATCH_CONTAINER, "container_patch": ContainerPatch(container="app", env={"POOL": "40"})},
                 "env", {"MODE": "a", "POOL": "40"}),
                ("a changed variable", {"kind": ActionKind.PATCH_CONTAINER, "container_patch": ContainerPatch(container="app", env={"MODE": "b"})},
                 "env", {"MODE": "b"}),
                ("the only variable taken away", {"kind": ActionKind.PATCH_CONTAINER, "container_patch": ContainerPatch(container="app", env={"MODE": None})},
                 "env", {})):
            before = live()
            c = begin("fc_" + name.replace(" ", "_"), **action)
            ship(c)
            prove(c)
            repo.commit("an image", image=next(images))
            now = look()
            check(f"{name} stays, the image arrives", now[key] == want and now["image"] == repo.web["image"], now)
            argo.release("web", c.id)
            time.sleep(10)
            if name == "a new variable":  # Argo CD may leave what Git never had: that is said in the pull request
                print("   without the rule:", live()[key], flush=True)
                api("PATCH", WEB, {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [{"name": "POOL", "$patch": "delete"}]}]}}}}, STRATEGIC)
                time.sleep(5)
            check("  and without the rule Git counts", live()[key] == before[key], live())
        c = begin("fc_image", kind=ActionKind.PATCH_CONTAINER, container_patch=ContainerPatch(container="app", image=f"{PAUSE}3.8"))
        ship(c)
        prove(c)
        repo.commit("more memory", memory="900Mi")
        now = look()
        check("an image stays, the memory arrives", (now["image"], now["memory"]) == ("3.8", "900Mi"), now)
        argo.release("web", c.id)
        time.sleep(10)
        check("  and without the rule Git counts", live()["image"] == repo.web["image"], live())

    def serverside():
        """8. an application that syncs with server-side apply"""
        api("PATCH", APPS, {"spec": {"syncPolicy": {"syncOptions": ["ServerSideApply=true"]}}}, MERGE)
        c = begin("fc_ssa", **more)
        ship(c)
        prove(c)
        repo.commit("an image", image="3.8")
        now = look()
        check("the tested value stays, the image arrives", now["memory"] == "1125Mi" and now["image"] == "3.8", now)
        argo.release("web", c.id)
        time.sleep(10)
        check("  and without the rule Git counts", live()["memory"] == "900Mi" and app()["spec"]["syncPolicy"]["syncOptions"] == ["ServerSideApply=true"], live())

    part(alone)
    if (c := part(tested)) and not isinstance(c, bool):
        part(waiting, c)
    for fn in (closed, dead, nobody, others, serverside):
        part(fn)
    print("\n" + (f"{len(WRONG)} WRONG: {WRONG}" if WRONG else "all as it should be"), f"({time.time() - began:.0f} s)", flush=True)
    plane.stop()
    return len(WRONG)


if __name__ == "__main__":
    sys.exit(main())
