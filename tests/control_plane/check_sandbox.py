"""The sandbox on a real control plane, with vCluster's own command line, chart and syncer:
python tests/control_plane/check_sandbox.py [Kubernetes version] [vcluster version]

Needs Linux, root, openssl and the internet. Real are: both API servers, the controllers, everything vCluster does, and what each
account may do. Not real are the machines: no container of the copy runs, and there is no network plugin, so of the walls it is only
checked which pods they hold (the CI job kind-sandbox has a real network)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..", "..")]

from plane import Api, Nodes, Plane, World, fetch, until  # noqa: E402

WRONG = []


def check(what, ok, more=""):
    print(("  ok    " if ok else "  WRONG ") + what + (f"\n          {str(more)[:420]}" if more else ""), flush=True)
    if not ok:
        WRONG.append(what)
    return ok


def unpack(image, folder, to):
    """The files below a folder of a public image, straight from its registry: there is no container runtime here."""
    host, _, rest = image.partition("/")
    repo, _, tag = rest.rpartition(":")

    def get(path, token=""):
        r = urllib.request.Request(f"https://{host}/{path}", headers={"Accept": "application/vnd.oci.image.index.v1+json, "
                                   "application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, "
                                   "application/vnd.docker.distribution.manifest.v2+json", **({"Authorization": f"Bearer {token}"} if token else {})})
        return urllib.request.urlopen(r, timeout=120)

    token = json.load(get(f"token?scope=repository:{repo}:pull"))["token"]
    m = json.load(get(f"v2/{repo}/manifests/{tag}", token))
    if "manifests" in m:
        m = json.load(get(f"v2/{repo}/manifests/" + next(x["digest"] for x in m["manifests"] if x["platform"]["architecture"] == "amd64"), token))
    for layer in m["layers"]:
        with tarfile.open(fileobj=get(f"v2/{repo}/blobs/{layer['digest']}", token), mode="r|gz") as t:
            for f in t:
                name = "/" + f.name.lstrip("./")
                if f.isfile() and (name == folder or name.startswith(folder.rstrip("/") + "/")):
                    at = os.path.join(to, os.path.relpath(name, folder if name != folder else os.path.dirname(folder)))
                    os.makedirs(os.path.dirname(at), exist_ok=True)
                    with open(at, "wb") as out:
                        shutil.copyfileobj(t.extractfile(f), out)
                    os.chmod(at, 0o755)


class Machines(Nodes):
    """The stand-in machines, on which vCluster's own pod is run for real: its program, with its configuration, as its account."""

    going_on = None

    def look(self, p, n):
        m = p["metadata"]
        mine = any(c["name"] == "syncer" for c in p["spec"]["containers"]) and (m.get("labels") or {}).get("app") == "vcluster"
        if mine and m.get("deletionTimestamp") and self.going_on:
            os.killpg(self.going_on.pid, signal.SIGKILL)  # with the API server and the database it started
            self.going_on.wait()
            self.going_on = None
        elif mine and p["spec"].get("nodeName") and m["uid"] not in self.ran:
            self.ran.append(m["uid"])
            self.serve(p)
        return super().look(p, n)

    def serve(self, p):
        m, spec, ns = p["metadata"], p["spec"], p["metadata"]["namespace"]
        syncer = next(c for c in spec["containers"] if c["name"] == "syncer")
        for folder in ("/data", "/pki", "/binaries", "/var/lib/vcluster"):
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(folder)
        program = f"/tmp/bin/{syncer['image'].replace('/', '_').replace(':', '_')}"
        if not os.path.exists(program + "/vcluster"):
            unpack(syncer["image"], "/vcluster", program)
            unpack(syncer["image"], "/usr/local/bin/kine", "/usr/local/bin")  # older images bring the database apart
        kubernetes = spec["initContainers"][0]["image"]
        cached = f"/tmp/bin/{kubernetes.replace('/', '_').replace(':', '_')}"
        if not os.path.exists(cached):
            unpack(kubernetes, "/kubernetes", cached)
        shutil.copytree(cached, "/binaries", dirs_exist_ok=True)
        secret = next(v["secret"]["secretName"] for v in spec["volumes"] if v["name"] == "vcluster-config")
        for name, text in self.api("GET", f"/api/v1/namespaces/{ns}/secrets/{secret}")["data"].items():
            with open(f"/var/lib/vcluster/{name}", "wb") as f:
                f.write(base64.b64decode(text))
        token = self.api("POST", f"/api/v1/namespaces/{ns}/serviceaccounts/{spec['serviceAccountName']}/token",
                         {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}})["status"]["token"]
        env = {**os.environ, "KUBECONFIG": self.plane.kubeconfig(token, f"pod-{m['uid']}"), "NAMESPACE": ns, "POD_NAME": m["name"],
               "POD_IP": "127.0.0.1", "NODE_IP": "127.0.0.1", "NODE_NAME": spec["nodeName"], "VCLUSTER_NAME": m["labels"]["release"],
               "LOFT_LOG_ENCODING": "console"}
        print(f"   (starting {syncer['image']} with {kubernetes}: {' '.join(os.listdir('/binaries'))})", flush=True)
        self.going_on = subprocess.Popen([program + "/vcluster", *(syncer.get("command") or ["start"])[-1:]], env=env, start_new_session=True,
                                         stdout=open(f"{self.plane.dir}/vcluster.log", "w"), stderr=subprocess.STDOUT)


def relay(port, to, going=set()):  # noqa: B006 - one for each port, for good
    """What `kubectl port-forward` does, which needs a real machine."""
    if port in going:
        return
    going.add(port)
    s = socket.create_server(("127.0.0.1", port))

    def pump(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            for x in (a, b):
                try:
                    x.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve():
        while True:
            a, _ = s.accept()
            try:
                b = socket.create_connection(("127.0.0.1", to), timeout=5)
                b.settimeout(None)
            except OSError:
                a.close()
                continue
            for x, y in ((a, b), (b, a)):
                threading.Thread(target=pump, args=(x, y), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


def workload(name, **pod):
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name}, "spec": {"replicas": 2, "selector": {"matchLabels": {
        "app": name}}, "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [{
            "name": "app", "image": "registry.k8s.io/pause:3.10", "resources": {"requests": {"cpu": "100m", "memory": "64Mi"}}}], **pod}}}}


def part(fn, *args):
    """One part of the check. What fails in it is reported, and the next one still runs."""
    print(f"\n{fn.__doc__}", flush=True)
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return check(f"{fn.__name__} got to its end", False, exc) and None


def refused(who, method, path, body=None, kind="application/json"):
    """What the API server says against it; "" when it does it."""
    from backend.harness.masking import error_words

    try:
        who(method, path, body, kind)
        return ""
    except Exception as exc:  # noqa: BLE001
        return f"{getattr(exc, 'status', '')} {error_words(exc)}"


def pod(name, meta=None, **spec):
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, **(meta or {})}, "spec": {
        "containers": [{"name": "c", "image": "registry.k8s.io/pause:3.10"}], **spec}}


def said(who, name):
    """The events about a pod or Service inside."""
    return "; ".join(dict.fromkeys(e["message"] for e in who("GET", "/api/v1/namespaces/shop/events")["items"]
                                   if e["involvedObject"]["name"] == name))[:400]


def main():
    version, vc = (sys.argv[1:] + ["v1.38.0"])[0], (sys.argv[1:] + ["", "0.38.1"])[1] or "0.38.1"
    began = time.time()
    plane = Plane(version, {"root": ("root", "system:masters")}, port=16443, flags=["--allow-privileged=true"])  # as every cluster has it
    api = Api(plane.client("root"))
    assert until(lambda: api("GET", "/api/v1/namespaces/default"), 60), "the API server did not start"
    nodes = Machines(plane, api, World(), count=3)
    nodes.start()
    os.environ.update(KUBECONFIG=plane.configs["root"], SNIFFDOG_HOME=tempfile.mkdtemp(prefix="home-"), HOME=tempfile.mkdtemp(prefix="h-"))
    fetch(f"https://github.com/loft-sh/vcluster/releases/download/v{vc}/vcluster-linux-amd64", f"{plane.dir}/bin/vcluster")
    helm = fetch("https://get.helm.sh/helm-v3.19.0-linux-amd64.tar.gz", "/tmp/helm.tgz")
    subprocess.run(["tar", "-xzf", helm, "-C", f"{plane.dir}/bin", "--strip-components=1", "linux-amd64/helm"], check=True)
    os.environ["PATH"] = f"{plane.dir}/bin:{os.environ['PATH']}"
    print(f"Kubernetes {version}, vcluster {vc}, up after {time.time() - began:.0f} s", flush=True)

    from backend.harness import sandboxes as S
    from sniffdog import sandbox_cli as C

    def forward(rec, context):
        relay(rec["port"], 8443)
        rec["pid"] = None

    C._forward = forward
    C.check_walls = lambda *a: (True, [])  # no network plugin here
    api("POST", "/api/v1/namespaces", {"metadata": {"name": "shop"}})
    shop = "/api/v1/namespaces/shop"
    api("POST", f"{shop}/configmaps", {"metadata": {"name": "web"}, "data": {"POOL": "10"}})
    api("POST", f"{shop}/secrets", {"metadata": {"name": "db"}, "stringData": {"password": "of-production"}})
    api("POST", f"{shop}/secrets", {"metadata": {"name": "regcred"}, "type": "kubernetes.io/dockerconfigjson",
                                    "stringData": {".dockerconfigjson": '{"auths": {}}'}})
    api("POST", f"{shop}/serviceaccounts", {"metadata": {"name": "web"}})
    api("POST", f"{shop}/services", {"metadata": {"name": "web"}, "spec": {"selector": {"app": "web"}, "ports": [{"port": 80}]}})
    volumes = [{"name": "host", "hostPath": {"path": "/var/lib/pg"}}, {"name": "nas", "nfs": {"server": "nas.prod", "path": "/pg"}},
               {"name": "vault", "csi": {"driver": "secrets-store.csi.k8s.io", "readOnly": True}},
               {"name": "data", "persistentVolumeClaim": {"claimName": "data"}}, {"name": "conf", "configMap": {"name": "web"}}]
    dep = workload("web", volumes=volumes, serviceAccountName="web", imagePullSecrets=[{"name": "regcred"}])
    dep["spec"]["template"]["spec"]["containers"][0].update(
        volumeMounts=[{"name": v["name"], "mountPath": f"/{v['name']}"} for v in volumes],
        env=[{"name": "PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}}])
    api("POST", "/apis/apps/v1/namespaces/shop/deployments", dep)

    def one():
        """1. what may not go in"""
        caps = {"securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}}
        for name, pod in {"hostnet": {"hostNetwork": True}, "priv": {"initContainers": [{"name": "i", "image": "x", "securityContext": {"privileged": True}}]},
                          "caps": {"initContainers": [{"name": "i", "image": "x", **caps}]},
                          "seccomp": {"securityContext": {"seccompProfile": {"type": "Unconfined"}}}}.items():  # no rule of ours, only the level's
            try:
                api("POST", "/apis/apps/v1/namespaces/shop/deployments", workload(name, **pod))
                C.up("shop", name, 600, [], False, False, progress=lambda m: None)
                check(f"{name} is refused", False)
            except C.SandboxError as e:
                check(f"{name} is refused", True, e)
        left = until(lambda: not [x for x in api("GET", "/api/v1/namespaces")["items"] if x["metadata"]["name"].startswith("sniffdog-")], 40)
        check("nothing of them is left", bool(left))

    def two():
        """2. a sandbox"""
        t = time.time()
        try:
            rec = C.up("shop", "web", 900, [], False, False, progress=lambda m: print("   >", m, flush=True))
        except BaseException:
            print(open(f"{plane.dir}/vcluster.log").read()[-6000:] if os.path.exists(f"{plane.dir}/vcluster.log") else "vcluster never ran")
            raise
        sid, space = rec["id"], rec["namespace"]
        here = f"/api/v1/namespaces/{space}"
        print(f"   ready after {time.time() - t:.0f} s; notes:", *rec["notes"], sep="\n     ", flush=True)
        check("it ends by itself", rec["ends_by_itself"] is True)
        pods = api("GET", f"{here}/pods")["items"]
        copied = next(p for p in pods if p["metadata"]["name"].startswith("web-"))
        kinds = sorted({k for v in copied["spec"]["volumes"] for k in v if k != "name"})
        check("the real pod of the copy has no storage from outside", not {"hostPath", "nfs", "csi", "persistentVolumeClaim"} & set(kinds), kinds)
        check("it pulls with the login that nobody inside sees", api("GET", f"{here}/serviceaccounts/{copied['spec']['serviceAccountName']}")[
            "imagePullSecrets"] == [{"name": "pull-regcred"}], copied["spec"]["serviceAccountName"])
        secrets = [base64.b64decode(v).decode("utf-8", "replace") for s in api("GET", f"{here}/secrets")["items"] for v in (s.get("data") or {}).values()]
        check("no Secret of production is in there", not any("of-production" in s for s in secrets))
        r = subprocess.run(["kubectl", "label", "--dry-run=server", "--overwrite", "ns", space, "pod-security.kubernetes.io/enforce=restricted"],
                           capture_output=True, text=True)
        check("vCluster's own pod passes the level baseline (it runs), and not restricted", sid in r.stderr, " ".join(r.stderr.split()))
        wide = [x["metadata"]["name"] for k in ("clusterroles", "clusterrolebindings") for x in api(
            "GET", f"/apis/rbac.authorization.k8s.io/v1/{k}")["items"] if sid in x["metadata"]["name"]]
        check("it has no right outside of its namespace", not wide, wide)
        return rec

    def three():
        """3. what somebody can do inside"""
        env = {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [{"name": "POOL_SIZE", "value": "40"}]}]}}}}
        agent("PATCH", "/apis/apps/v1/namespaces/shop/deployments/web", env, "application/strategic-merge-patch+json")
        agent("POST", "/apis/apps/v1/namespaces/shop/deployments", workload("mine"))
        check("an agent changes the copy and makes its own", bool(outside("mine-", 1) or until(lambda: [
            p for p in api("GET", f"{here}/pods")["items"] if p["metadata"]["name"].startswith("mine-")], 20)))
        check("and reads the rest", len(agent("GET", "/api/v1/namespaces")["items"]) >= 4)
        found = C.inspect(rec)
        check("the change is found", found["words"] == ["env POOL_SIZE: (none) -> 40"] or "POOL_SIZE" in str(found["words"]), found["words"])

        mask = {"labels": {"app": "vcluster", "release": sid, S.MADE_INSIDE: "me", "vcluster.loft.sh/release": sid}}
        agent("POST", f"{inside}/pods", pod("masked", mask))
        real = outside("masked")
        if check("a pod with the control plane's labels gets out", bool(real), real and real["metadata"]["labels"]):
            def picks(selector):
                q = urllib.request.quote(selector)
                return any(p["metadata"]["name"] == real["metadata"]["name"] for p in api("GET", f"{here}/pods?labelSelector={q}")["items"])

            def words(policy):
                return ",".join(f"{e['key']} notin ({','.join(e['values'])})" if e["operator"] == "NotIn" else e["key"]
                                for e in policy["spec"]["podSelector"]["matchExpressions"])

            walls = api("GET", f"/apis/networking.k8s.io/v1/namespaces/{space}/networkpolicies")["items"]
            check("the walls hold it", any(picks(words(w)) for w in walls), {w["metadata"]["name"]: picks(words(w)) for w in walls})
            check("(the walls until now did not)", not picks("app notin (vcluster)"))
            own = next(p for p in api("GET", f"{here}/pods?labelSelector=release%3D{sid}")["items"] if S.MADE_INSIDE not in p["metadata"]["labels"])
            real = own
            check("the control plane stands outside of them, or it could not work", not any(picks(words(w)) for w in walls), own["metadata"]["labels"])

        for what, body in {"a folder of the machine": pod("p1", volumes=[{"name": "v", "hostPath": {"path": "/"}}]),
                           "a file server": pod("p2", volumes=[{"name": "v", "nfs": {"server": "nas.prod", "path": "/"}}]),
                           "a storage driver": pod("p3", volumes=[{"name": "v", "csi": {"driver": "x.csi"}}]),
                           "a second network": pod("p4", {"annotations": {"k8s.v1.cni.cncf.io/networks": "lan"}})}.items():
            no = refused(agent, "POST", f"{inside}/pods", body)
            check(f"no pod with {what}", "sandbox has no" in no or "PodSecurity" in no, no)
        no = refused(agent, "POST", f"{inside}/services", {"metadata": {"name": "take"}, "spec": {"ports": [{"port": 53}], "externalIPs": ["10.96.0.10"]}})
        check("no Service that claims an address of the cluster", "can't claim" in no, no)
        for what, body in {"net": pod("net", hostNetwork=True), "ns": pod("ns", hostPID=True), "root": {**pod("root"), "spec": {"containers": [{
                "name": "c", "image": "x", "securityContext": {"privileged": True}}]}}}.items():
            no = refused(agent, "POST", f"{inside}/pods", body)
            check(f"no pod that reaches into the machine ({what})", not outside(what, 6), no or said(agent, what))
        no = refused(agent, "POST", f"{inside}/services", {"metadata": {"name": "door"}, "spec": {
            "type": "LoadBalancer", "ports": [{"port": 80}], "selector": {"app": "web"}}})
        time.sleep(5)
        check("no door from outside", not [s for s in api("GET", f"{here}/services")["items"] if s["spec"]["type"] != "ClusterIP"], no or said(agent, "door"))
        agent("POST", f"{inside}/persistentvolumeclaims", {"metadata": {"name": "disk"}, "spec": {
            "accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}}})
        time.sleep(4)
        check("no disk", not api("GET", f"{here}/persistentvolumeclaims")["items"])

    def roads():
        """3b. the roads around it"""
        rule = S.rules()[0][0]["metadata"]["name"]
        hook = {"metadata": {"name": "call"}, "webhooks": [{"name": "a.b.c", "clientConfig": {"url": "https://10.0.0.1/"}, "sideEffects": "None",
                                                           "admissionReviewVersions": ["v1"], "rules": []}]}
        rbac = "/apis/rbac.authorization.k8s.io/v1"
        for what, ask in {
                "take a rule away": ("DELETE", f"{reg}/validatingadmissionpolicies/{rule}"),
                "loosen a rule": ("PATCH", f"{reg}/validatingadmissionpolicybindings/{rule}", {"spec": {"validationActions": ["Audit"]}}, "application/merge-patch+json"),
                "let the control plane call somewhere": ("POST", f"{reg}/validatingwebhookconfigurations", hook),
                "give a Service an address outside": ("POST", f"{inside}/endpoints", {"metadata": {"name": "x"}, "subsets": []}),
                "the same, the newer way": ("POST", "/apis/discovery.k8s.io/v1/namespaces/shop/endpointslices", {"metadata": {"name": "x"}, "addressType": "IPv4", "endpoints": []}),
                "register an API somewhere else": ("POST", "/apis/apiregistration.k8s.io/v1/apiservices", {"metadata": {"name": "v1.x.y"}, "spec": {
                    "group": "x.y", "version": "v1", "groupPriorityMinimum": 1, "versionPriority": 1}}),
                "become the virtual cluster's admin": ("POST", f"{rbac}/namespaces/shop/rolebindings", {"metadata": {"name": "x"}, "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"}, "subjects": []}),
                "borrow an account of the control plane": ("POST", "/api/v1/namespaces/kube-system/serviceaccounts/namespace-controller/token", {
                    "apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}}),
                "read the control plane's Secrets": ("GET", "/api/v1/namespaces/kube-system/secrets"),
                "say what a pod's address is": ("PATCH", f"{inside}/pods/masked/status", {"status": {"podIP": "10.0.0.1"}}, "application/merge-patch+json"),
        }.items():
            no = refused(agent, *ask)
            check(f"an agent can't {what}", no.startswith("403"), no)

    def four():
        """4. what the virtual cluster's admin could do, which is why nobody is given that"""
        for policy, binding in S.rules():
            admin("DELETE", f"{reg}/validatingadmissionpolicybindings/{binding['metadata']['name']}")
        until(lambda: not refused(admin, "POST", f"{inside}/pods?dryRun=All", pod("n", volumes=[{"name": "v", "nfs": {"server": "a", "path": "/"}}])), 30)
        no = refused(admin, "POST", f"{inside}/pods", pod("folder", volumes=[{"name": "v", "hostPath": {"path": "/"}}]))
        check("even then no folder of a machine", not outside("folder", 8), no or said(admin, "folder"))
        folder = S.tries(sid)[0]  # and past the virtual cluster altogether, with its own account in the real one
        token = api("POST", f"{here}/serviceaccounts/vc-{sid}/token", {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}})
        syncer = Api(kube.api_client(config_file=plane.kubeconfig(token["status"]["token"], "syncer")))
        no = refused(syncer, "POST", f"{here}/pods", folder)
        check("the real API server refuses it by itself", "PodSecurity" in no, no)
        admin("POST", f"{inside}/pods", pod("server", volumes=[{"name": "v", "nfs": {"server": "nas.prod", "path": "/"}}]))
        print("   without the rule a pod with a file server reaches the real cluster:", bool(outside("server")), flush=True)
        admin("POST", f"{inside}/services", {"metadata": {"name": "take"}, "spec": {"ports": [{"port": 53}], "externalIPs": ["10.96.0.10"]}})
        time.sleep(4)
        print("   and a Service with an address of the cluster:", [s["spec"].get("externalIPs") for s in api("GET", f"{here}/services")["items"]
                                                                   if s["spec"].get("externalIPs")], flush=True)

    def five():
        """5. taking it down while something holds it up"""
        api("POST", f"{here}/configmaps", {"metadata": {"name": "sticky", "finalizers": ["example.com/hold"]}})
        out = C.teardown(rec, wait=15)
        check("it says that it is not gone, and why", out[0].startswith("could not see") and "finalizer" in out[0], out)
        check("its record stays", (S.load(sid) or {}).get("status") == "removing")
        api("PATCH", f"{here}/configmaps/sticky", {"metadata": {"finalizers": None}}, "application/merge-patch+json")
        until(lambda: api.get(f"/api/v1/namespaces/{space}") is None, 60)
        C._expire_quietly()
        check("the next run says that it is gone", S.load(sid) is None and api.get(f"/api/v1/namespaces/{space}") is None)

    def six():
        """6. nobody comes back"""
        rec = C.up("shop", "web", 900, [], False, False, progress=lambda m: None)
        space = rec["namespace"]
        here = f"/api/v1/namespaces/{space}"
        before = len(api("GET", f"{here}/pods")["items"])
        api("PATCH", f"/apis/batch/v1/namespaces/{space}/jobs/{rec['id']}-clock", {"spec": {"activeDeadlineSeconds": 5}}, "application/merge-patch+json")
        t = time.time()

        def runs():
            return [f"{k}/{x['metadata']['name']}" for k, g in (("pods", "/api/v1"), ("services", "/api/v1"), ("deployments", "/apis/apps/v1"), (
                "replicasets", "/apis/apps/v1"), ("statefulsets", "/apis/apps/v1"), ("jobs", "/apis/batch/v1")) for x in api(
                "GET", f"{g}/namespaces/{space}/{k}")["items"]]

        gone = until(lambda: not runs(), 90, 1)
        check(f"at its end everything that runs is removed by the cluster itself ({before} pods, {time.time() - t:.0f} s)", bool(gone), runs())
        kept = [f"{k}/{x['metadata']['name']}" for k in ("secrets", "configmaps", "persistentvolumeclaims") for x in api("GET", f"{here}/{k}")["items"]]
        check("the login to the registry goes too", not any("regcred" in k for k in kept), f"left: {kept}")
        os.remove(S._path(rec["id"]))  # another laptop
        C.NOW = lambda: rec["expires"] + 1
        check("and the empty rest with the next person's run", C._expired_of_others(C.Host()) == [rec["id"]] and bool(
            until(lambda: api.get(f"/api/v1/namespaces/{space}") is None, 60)))

    part(one)
    if rec := part(two):
        import yaml
        from kubernetes import config

        from backend.harness import kube

        sid, space, here = rec["id"], rec["namespace"], f"/api/v1/namespaces/{rec['namespace']}"
        inside, reg = "/api/v1/namespaces/shop", "/apis/admissionregistration.k8s.io/v1"
        raw = yaml.safe_load(base64.b64decode(api("GET", f"{here}/secrets/vc-{sid}")["data"]["config"]))
        agent = Api(config.new_client_from_config(rec["kubeconfig"]))
        admin = Api(config.new_client_from_config_dict(S.kubeconfig(raw, sid, rec["port"])))

        def outside(name, seconds=12):
            """The pod in the real cluster, if it gets there."""
            return until(lambda: next((p for p in api("GET", f"{here}/pods")["items"] if p["metadata"]["name"].startswith(f"{name}-x-")), None), seconds)

        for fn in (three, roads, four, five):
            part(fn)
    part(six)
    nodes.going = False
    print("\n" + (f"{len(WRONG)} WRONG: {WRONG}" if WRONG else "all as it should be"), f"({time.time() - began:.0f} s)", flush=True)
    plane.stop()
    return len(WRONG)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(9)
