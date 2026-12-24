"""A real Kubernetes control plane as plain processes (etcd, the API server, the controllers) on a Linux machine, and a stand-in
for what needs more than one machine: the nodes that run pods, and the Prometheus that measures them.

The nodes are not real, but what runs on them is where it matters: a pod with the kubectl image is run for real, with the
same kubectl, its own service account's token and its own ConfigMap, so a timer does here what it may and can do in a cluster."""

from __future__ import annotations

import base64
import http.server
import json
import math
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request

ETCD = "v3.6.5"


def until(fn, seconds=25.0, every=0.25):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if out := fn():
                return out
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    return None


def fetch(url, to):
    if not os.path.exists(to):
        os.makedirs(os.path.dirname(to), exist_ok=True)
        urllib.request.urlretrieve(url, to)
        os.chmod(to, 0o755)
    return to


class Plane:
    """``users``: {token: (user name, group or "")}. Everyone authenticates with '<token>-token'. ``flags``: more for the API server."""

    def __init__(self, version, users, port=6443, flags=()):
        self.version, self.port, self.procs = version, port, []
        self.dir = d = tempfile.mkdtemp(prefix="cp-")

        def binary(name):
            return fetch(f"https://dl.k8s.io/release/{version}/bin/linux/amd64/{name}", f"/tmp/bin/{name}-{version}")

        api, kcm, self.kubectl = binary("kube-apiserver"), binary("kube-controller-manager"), binary("kubectl")
        os.makedirs(f"{d}/bin")
        os.symlink(self.kubectl, f"{d}/bin/kubectl")  # by the name a person calls it
        if not os.path.exists("/tmp/bin/etcd"):
            tgz = fetch(f"https://github.com/etcd-io/etcd/releases/download/{ETCD}/etcd-{ETCD}-linux-amd64.tar.gz", "/tmp/etcd.tgz")
            subprocess.run(["tar", "-xzf", tgz, "-C", "/tmp/bin", "--strip-components=1", f"etcd-{ETCD}-linux-amd64/etcd"], check=True)
        subprocess.run(f"openssl genrsa -out {d}/sa.key 2048 && openssl rsa -in {d}/sa.key -pubout -out {d}/sa.pub", shell=True,
                       check=True, capture_output=True)
        everyone = {**users, "kcm": ("system:kube-controller-manager", "")}
        with open(f"{d}/tokens.csv", "w") as f:
            for i, (tok, (name, group)) in enumerate(everyone.items()):
                f.write(f"{tok}-token,{name},{i}" + (f',"{group}"' if group else "") + "\n")
        e = port + 1000
        self.start("etcd", "/tmp/bin/etcd", "--data-dir", f"{d}/etcd", "--listen-client-urls", f"http://127.0.0.1:{e}",
                   "--advertise-client-urls", f"http://127.0.0.1:{e}", "--listen-peer-urls", f"http://127.0.0.1:{e + 1}", "--unsafe-no-fsync")
        self.start("api", api, f"--etcd-servers=http://127.0.0.1:{e}", f"--secure-port={port}", f"--cert-dir={d}/certs",
                   "--authorization-mode=RBAC", f"--token-auth-file={d}/tokens.csv", f"--service-account-key-file={d}/sa.pub",
                   f"--service-account-signing-key-file={d}/sa.key", "--service-account-issuer=https://kubernetes.default.svc",
                   "--service-cluster-ip-range=10.96.0.0/16", "--bind-address=127.0.0.1", "--advertise-address=127.0.0.1",
                   "--endpoint-reconciler-type=none", *flags)
        self.configs = {tok: self.kubeconfig(f"{tok}-token", tok) for tok in everyone}
        self.start("kcm", kcm, f"--kubeconfig={self.configs['kcm']}", f"--service-account-private-key-file={d}/sa.key",
                   "--use-service-account-credentials=true", "--leader-elect=false", f"--secure-port={port + 2000}", f"--cert-dir={d}/certs2",
                   "--controllers=*,-node-lifecycle-controller,-pod-garbage-collector-controller,-taint-eviction-controller")

    def start(self, name, *cmd):
        self.procs.append(subprocess.Popen(cmd, stdout=open(f"{self.dir}/{name}.log", "w"), stderr=subprocess.STDOUT,
                                           start_new_session=True))

    def kubeconfig(self, token, name):
        p = f"{self.dir}/{name}.kubeconfig"
        with open(p, "w") as f:
            json.dump({"apiVersion": "v1", "kind": "Config", "current-context": "production", "contexts": [
                {"name": "production", "context": {"cluster": "c", "user": "u"}}], "clusters": [
                {"name": "c", "cluster": {"server": f"https://127.0.0.1:{self.port}", "insecure-skip-tls-verify": True}}],
                "users": [{"name": "u", "user": {"token": token}}]}, f)
        return p

    def client(self, tok):
        """A client made the way the product makes it."""
        import urllib3

        from backend.harness import kube

        urllib3.disable_warnings()
        return kube.api_client(config_file=self.configs[tok], timeout=30)

    def stop(self):
        for p in reversed(self.procs):
            p.kill()


class Api:
    """Plain requests as one user: api("GET", path), api("PATCH", path, body, kind=...). Raises on anything but success."""

    def __init__(self, client):
        self.client = client

    def __call__(self, method, path, body=None, kind="application/json"):
        from backend.harness import kube

        status, data = kube.request(self.client, method, path, body=body, content_type=kind)
        if not 200 <= status <= 299:
            raise kube.api_error(status, kube._reason(data))
        return json.loads(data or b"{}")

    def get(self, path):
        try:
            return self("GET", path)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 404:
                return None
            raise


class Nodes(threading.Thread):
    """Plays the machines. Pods it finds are placed and run, a pod whose image says "broken" crashes, and pods that are deleted
    are gone a moment later. A kubectl pod's containers are run for real, one after the other, as its service account."""

    def __init__(self, plane, api, world, count=7, starts_in=2.0):
        super().__init__(daemon=True)
        self.plane, self.api, self.world, self.going, self.starts_in = plane, api, world, True, starts_in
        self.seen, self.ran, self.stopped = {}, [], set()
        self.no_image, self.slow = set(), {}  # namespaces whose machines can't get kubectl's image, or only after so many seconds
        for i in range(count):
            self.join(f"node-{i}", None, "small" if i < count - 2 else "big")
        self.count = count

    def join(self, name, taints=None, size="small"):
        """One more machine; with ``taints``, only for the pods that tolerate them."""
        self.api("POST", "/api/v1/nodes", {"metadata": {"name": name, "labels": {"node.kubernetes.io/instance-type": size}}})
        self.api("PATCH", f"/api/v1/nodes/{name}/status", {"status": {
            "conditions": [{"type": "Ready", "status": "True", "reason": "KubeletReady"}],
            "allocatable": {"cpu": "64", "memory": "256Gi", "pods": "500"}, "capacity": {"cpu": "64", "memory": "256Gi", "pods": "500"}}},
            kind="application/merge-patch+json")
        # a new node is marked as not ready, and the controller that would take that off again is not running
        self.api("PATCH", f"/api/v1/nodes/{name}", {"spec": {"taints": taints}}, kind="application/merge-patch+json")

    def run(self):
        n = 0
        while self.going:
            try:
                for p in self.api("GET", "/api/v1/pods").get("items") or []:
                    n += self.look(p, n)
            except Exception as exc:  # noqa: BLE001 - objects come and go under it
                if self.going and getattr(exc, "status", None) not in (404, 409, 422):
                    print("   (nodes:", str(exc)[:150], ")", flush=True)
            time.sleep(0.2)

    def look(self, p, n):
        m = p["metadata"]
        at, uid, now = f"/api/v1/namespaces/{m['namespace']}/pods/{m['name']}", m["uid"], time.time()
        if m.get("deletionTimestamp"):
            if p["spec"].get("nodeName") not in self.stopped:
                self.api("DELETE", at, {"gracePeriodSeconds": 0})
                self.world.gone(uid)
            return 0
        if not p["spec"].get("nodeName"):
            wanted = re.search(r'"metadata.name", "operator": "In", "values": \["([^"]+)"\]', json.dumps((p["spec"].get("affinity") or {})))  # a DaemonSet's pod
            self.api("POST", f"{at}/binding", {"apiVersion": "v1", "kind": "Binding", "metadata": {"name": m["name"]},
                                               "target": {"kind": "Node", "name": wanted.group(1) if wanted else f"node-{n % self.count}"}})
            self.seen[uid] = now
            return 1
        if p["spec"]["containers"][0]["image"].startswith("registry.k8s.io/kubectl"):
            if uid not in self.ran:
                self.ran.append(uid)
                threading.Thread(target=self.job, args=(p, at), daemon=True).start()
            return 0
        since, phase = self.seen.setdefault(uid, now), (p.get("status") or {}).get("phase")
        if now - since < self.starts_in:
            return 0
        broken = "broken" in p["spec"]["containers"][0]["image"]
        deaths = int((now - since) // 10) if broken else 0
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in (p.get("status") or {}).get("conditions") or [])
        if phase == "Running" and (ready or broken and self.world.deaths.get(uid) == deaths):
            return 0
        self.world.deaths[uid] = deaths
        stamp, word = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "False" if broken else "True"
        state = {"waiting": {"reason": "CrashLoopBackOff"}} if broken else {"running": {"startedAt": stamp}}
        last = {"terminated": {"reason": "Error", "exitCode": 1, "startedAt": stamp, "finishedAt": stamp}} if deaths else {}
        self.api("PATCH", f"{at}/status", {"status": {
            "phase": "Running", "startTime": stamp, "podIP": f"10.1.{n // 250}.{n % 250 + 1}",
            "conditions": [{"type": t, "status": "True" if t in ("PodScheduled", "Initialized") else word, "lastTransitionTime": stamp}
                           for t in ("PodScheduled", "Initialized", "ContainersReady", "Ready")],
            "containerStatuses": [{"name": c["name"], "image": c["image"], "imageID": "x", "ready": not broken, "started": not broken,
                                   "restartCount": deaths, "state": state, "lastState": last} for c in p["spec"]["containers"]]}},
            kind="application/merge-patch+json")
        if not broken:
            self.world.born(p)
        return 1

    def job(self, p, at):
        """Run a kubectl pod: every init container, then its container, each only after the one before it succeeded."""
        m, spec = p["metadata"], p["spec"]
        ns, work, told = m["namespace"], tempfile.mkdtemp(prefix="pod-"), []
        try:
            if ns in self.no_image:
                self.phase(at, "Pending", spec, spec["initContainers"][0] if spec.get("initContainers") else spec["containers"][0],
                           {"waiting": {"reason": "ImagePullBackOff", "message": "Back-off pulling image"}})
                return
            time.sleep(self.slow.get(ns, 0))
            token = self.api("POST", f"/api/v1/namespaces/{ns}/serviceaccounts/{spec['serviceAccountName']}/token",
                             {"apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {}})["status"]["token"]
            config, mounts = self.plane.kubeconfig(token, f"pod-{m['uid']}"), {}
            for v in spec.get("volumes") or []:
                if v.get("configMap"):
                    data = self.api("GET", f"/api/v1/namespaces/{ns}/configmaps/{v['configMap']['name']}").get("data") or {}
                    os.makedirs(f"{work}/{v['name']}", exist_ok=True)
                    for name, text in data.items():
                        with open(f"{work}/{v['name']}/{name}", "w", encoding="utf-8") as f:
                            f.write(text)
                    mounts[v["name"]] = f"{work}/{v['name']}"
                elif v.get("secret"):
                    data = self.api("GET", f"/api/v1/namespaces/{ns}/secrets/{v['secret']['secretName']}").get("data") or {}
                    os.makedirs(f"{work}/{v['name']}", exist_ok=True)
                    for name, text in data.items():
                        with open(f"{work}/{v['name']}/{name}", "wb") as f:
                            f.write(base64.b64decode(text))
                    mounts[v["name"]] = f"{work}/{v['name']}"
            self.phase(at, "Running")
            for c in [*(spec.get("initContainers") or []), *spec["containers"]]:
                args = list(c["args"])
                for vm in c.get("volumeMounts") or []:
                    args = [a.replace(vm["mountPath"], mounts[vm["name"]]) if vm["name"] in mounts else a for a in args]
                r = subprocess.Popen([self.plane.kubectl, *args], env={"KUBECONFIG": config, "HOME": work, "PATH": os.environ["PATH"]},
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                while r.poll() is None:
                    time.sleep(0.3)
                    if self.api.get(at) is None:  # the pod was deleted under it
                        r.kill()
                        told.append((c["args"], "killed", ""))
                        return
                out = (r.stdout.read() or "").strip()
                told.append((c["args"], r.returncode, out))
                if r.returncode:
                    self.phase(at, "Failed", spec, c, {"terminated": {"exitCode": r.returncode, "reason": "Error", "message": out[-2000:]}})
                    return
            self.phase(at, "Succeeded")
        except Exception as exc:  # noqa: BLE001
            if self.api.get(at) is not None:  # it is gone once it has taken its own job away
                told.append(("", "error", str(exc)[:200]))
        finally:
            self.world.jobs.append({"pod": m["name"], "ns": ns, "at": time.time(), "steps": told})
            shutil.rmtree(work, ignore_errors=True)

    def phase(self, at, phase, spec=None, container=None, state=None):
        """``state`` of one of its containers, as a machine reports it."""
        more = {}
        if container is not None:
            group = "initContainerStatuses" if container in (spec.get("initContainers") or []) else "containerStatuses"
            more = {group: [{"name": container["name"], "image": container["image"], "imageID": "", "ready": False, "restartCount": 0,
                             "state": state}]}
        self.api("PATCH", f"{at}/status", {"status": {"phase": phase, **more}}, kind="application/merge-patch+json")


class World:
    """What the pods use. Each differs from its siblings for good, as real ones do; its memory follows its CACHE_MB, and fills
    after a start. Pods that are gone are remembered, as Prometheus does."""

    def __init__(self, seed=7, spread=0.03, warm=20.0):
        self.r, self.spread, self.warm, self.lock = random.Random(seed), spread, warm, threading.Lock()
        self.pods, self.deaths, self.jobs = {}, {}, []

    def born(self, pod):
        c, uid = pod["spec"]["containers"][0], pod["metadata"]["uid"]
        env = {e["name"]: e.get("value") for e in c.get("env") or []}
        with self.lock:
            self.pods.setdefault(uid, {"name": pod["metadata"]["name"], "ns": pod["metadata"]["namespace"], "at": time.time(), "end": None,
                                       "cache": float(env.get("CACHE_MB") or 0), "own": math.exp(self.r.gauss(0, self.spread))})

    def gone(self, uid):
        with self.lock:
            if uid in self.pods and self.pods[uid]["end"] is None:
                self.pods[uid]["end"] = time.time()

    def answer(self, q, at):
        if q.replace(" ", "") in ("vector(1)", "1"):
            return [({}, 1.0)]
        ns, pat = re.search(r'namespace="([^"]*)"', q), re.search(r'pod=~"([^"]*)"', q)
        name = re.compile(pat.group(1)) if pat else re.compile(".*")
        with self.lock:
            mine = [p for p in self.pods.values() if name.fullmatch(p["name"]) and (not ns or p["ns"] == ns.group(1))
                    and p["at"] <= at and (p["end"] is None or at < p["end"])]
        if not mine:
            return []

        def memory(p):
            return (130 + p["cache"] * (1 - math.exp(-(at - p["at"]) / self.warm))) * p["own"] * (1 + self.r.gauss(0, 0.01))

        if "kube_pod_created" in q:
            value = lambda p: p["at"]  # noqa: E731
        elif "container_memory_working_set_bytes" in q and "resource_limits" in q:
            value = lambda p: 100 * memory(p) / 512  # noqa: E731
        elif "container_memory_working_set_bytes" in q:
            value = lambda p: memory(p) * (1 if "1048576" in q else 1048576)  # noqa: E731
        elif 'code=~"5' in q or "restarts_total" in q or "pod_status_ready" in q:
            value = lambda p: 0.0  # noqa: E731
        elif "http_requests_total" in q or "network_receive" in q:
            value = lambda p: 40 * (1 + self.r.gauss(0, .03))  # noqa: E731
        else:
            return []
        if re.search(r"by \((le, )?pod\)", q):
            return [({"pod": p["name"], "namespace": p["ns"]}, value(p)) for p in mine]
        every = [value(p) for p in mine]
        mean = 'code=~"5' in q or "resource_limits" in q
        return [({}, sum(every) / (len(every) if mean else 1))]


def prometheus(world, port):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            self.reply(u.path, dict(urllib.parse.parse_qsl(u.query)))

        def do_POST(self):  # noqa: N802
            self.reply(self.path, dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())))

        def reply(self, path, q):
            at = float(q.get("time") or q.get("end") or time.time())
            rows = world.answer(q.get("query", ""), at)
            if path.endswith("/query_range"):
                data = {"resultType": "matrix", "result": [{"metric": m, "values": [[at, str(v)]]} for m, v in rows]}
            else:
                data = {"resultType": "vector", "result": [{"metric": m, "value": [at, str(v)]} for m, v in rows]}
            raw = json.dumps({"status": "success", "data": data if "query" in path else {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    s = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}"
