"""A pretend cluster over real HTTP, and the real program run against it: as its own process, with a home folder, a PATH and
a keychain of its own, so that nothing of the machine it runs on is seen or changed.

    with Pretend() as cluster:
        cluster.workload("shop", "checkout", replicas=2)
        cluster.may = lambda verb, group, resource, namespace: namespace == "shop"
        out = cluster.sniffdog("brief")
        assert out.code == 0 and "checkout" in out.text

As a process of its own, for a client that is not Python (it prints the kubeconfig to use, and runs until it is stopped):

    python -m tests.pretend [--tls] [--port 8001]
"""

from __future__ import annotations

import copy
import gzip
import http.server
import hashlib
import json
import os
import queue
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def made_up(i: int) -> str:
    """The end of a pod's name, in the characters Kubernetes uses for it."""
    return "".join("bcdfghjklm"[int(digit)] for digit in f"{i:05d}")


def template_hash(text: str) -> str:
    """As Kubernetes writes a pod-template-hash: a number of 32 bits, and one of ten characters for each of its digits."""
    return "".join("456789bcdf"[int(digit)] for digit in str(int(hashlib.sha256(text.encode()).hexdigest()[:8], 16)))


# group/version -> plural -> (kind, lives in a namespace)
KINDS: dict[str, dict[str, tuple[str, bool]]] = {
    "v1": {"pods": ("Pod", True), "services": ("Service", True), "events": ("Event", True), "nodes": ("Node", False),
           "namespaces": ("Namespace", False), "configmaps": ("ConfigMap", True), "secrets": ("Secret", True),
           "serviceaccounts": ("ServiceAccount", True), "endpoints": ("Endpoints", True),
           "persistentvolumeclaims": ("PersistentVolumeClaim", True), "persistentvolumes": ("PersistentVolume", False),
           "resourcequotas": ("ResourceQuota", True), "limitranges": ("LimitRange", True)},
    "apps/v1": {"deployments": ("Deployment", True), "replicasets": ("ReplicaSet", True), "daemonsets": ("DaemonSet", True),
                "statefulsets": ("StatefulSet", True), "controllerrevisions": ("ControllerRevision", True)},
    "batch/v1": {"jobs": ("Job", True), "cronjobs": ("CronJob", True)},
    "discovery.k8s.io/v1": {"endpointslices": ("EndpointSlice", True)},
    "networking.k8s.io/v1": {"ingresses": ("Ingress", True), "ingressclasses": ("IngressClass", False),
                             "networkpolicies": ("NetworkPolicy", True)},
    "policy/v1": {"poddisruptionbudgets": ("PodDisruptionBudget", True)},
    "autoscaling/v2": {"horizontalpodautoscalers": ("HorizontalPodAutoscaler", True)},
    "storage.k8s.io/v1": {"storageclasses": ("StorageClass", False), "volumeattachments": ("VolumeAttachment", False),
                          "csidrivers": ("CSIDriver", False)},
    "scheduling.k8s.io/v1": {"priorityclasses": ("PriorityClass", False)},
    "admissionregistration.k8s.io/v1": {"validatingwebhookconfigurations": ("ValidatingWebhookConfiguration", False),
                                        "mutatingwebhookconfigurations": ("MutatingWebhookConfiguration", False)},
    "apiregistration.k8s.io/v1": {"apiservices": ("APIService", False)},
    "coordination.k8s.io/v1": {"leases": ("Lease", True)},
    "certificates.k8s.io/v1": {"certificatesigningrequests": ("CertificateSigningRequest", False)},
    "rbac.authorization.k8s.io/v1": {"roles": ("Role", True), "rolebindings": ("RoleBinding", True),
                                     "clusterroles": ("ClusterRole", False), "clusterrolebindings": ("ClusterRoleBinding", False)},
}
SHORT = {"pods": ["po"], "services": ["svc"], "configmaps": ["cm"], "namespaces": ["ns"], "nodes": ["no"], "events": ["ev"],
         "deployments": ["deploy"], "replicasets": ["rs"], "statefulsets": ["sts"], "daemonsets": ["ds"], "ingresses": ["ing"],
         "horizontalpodautoscalers": ["hpa"], "persistentvolumeclaims": ["pvc"], "cronjobs": ["cj"]}
PATH = re.compile(r"^/(?:api/(?P<core>v1)|apis/(?P<group>[^/]+)/(?P<version>[^/]+))"
                  r"(?:/namespaces/(?P<ns>[^/]+)(?=/[^/]+))?/(?P<plural>[a-z]+)(?:/(?P<name>[^/]+))?(?:/(?P<sub>.+))?$")


def iso(ago: float = 0.0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


@dataclass
class Ran:
    code: int
    out: str
    err: str
    took: float

    @property
    def text(self) -> str:
        return self.out + self.err

    def lines(self) -> list[str]:
        return [ln.rstrip() for ln in self.text.splitlines() if ln.strip()]


class Pretend:
    """One pretend cluster. What it answers can be changed while it runs."""

    def __init__(self, *, tls: bool = False, version: str = "v1.33.2", port: int = 0) -> None:
        self.version, self.lock = version, threading.RLock()
        self.objects: dict[tuple[str, str], dict[tuple[str, str], dict]] = {}
        self.may = lambda verb, group, resource, namespace: True  # who may do what
        self.delay = 0.0  # seconds before every answer
        self.ahead = 0.0  # seconds this cluster's clock is ahead of the machine's
        self.sent = 0  # bytes
        self.login = ""  # what the last request showed as its login
        self.watching: list[tuple] = []  # who follows what as it happens: (plural, namespace, their queue)
        self.compress_streams = False  # a gateway in front of the API that compresses everything it is allowed to
        self.fault = None  # (method, path) -> (status, body, headers) | "hang" | "cut" | None, asked before anything else
        self.prom = None  # (path, params) -> data, for a Prometheus behind the Service monitoring/prometheus
        self.asked: list[tuple[str, str]] = []
        self.logs: dict[str, str | bytes] = {}
        self._made, self._lists, self._closed = 0, {}, threading.Event()
        self.folder = Path(tempfile.mkdtemp(prefix="pretend-"))
        self.home, self.bin, self.sniffdog_home = self.folder / "home", self.folder / "bin", self.folder / "home" / ".sniffdog"
        for d in (self.home, self.bin, self.folder / "tmp"):
            d.mkdir(parents=True)
        self.server = _Server(("127.0.0.1", port), _Handler)
        self.server.cluster = self
        self.ca = ""
        if tls:
            self.ca, key = _certificate(self.folder)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.ca, key)
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"{'https' if tls else 'http'}://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.kubeconfig = self.write_kubeconfig("config", [self.context()])
        self.add("v1", "namespaces", {"metadata": {"name": "default"}})
        self.add("v1", "namespaces", {"metadata": {"name": "kube-system"}})

    def __enter__(self) -> "Pretend":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def close(self) -> None:
        self._closed.set()
        self.server.shutdown()
        self.server.server_close()

    # ── what is in it ──

    def add(self, version: str, plural: str, obj: dict) -> dict:
        kind, spaced = KINDS[version][plural]
        with self.lock:
            self._made += 1
            meta = obj.setdefault("metadata", {})
            if spaced:
                meta.setdefault("namespace", "default")
            meta.setdefault("uid", f"00000000-0000-4000-8000-{self._made:012d}")
            meta["resourceVersion"] = str(1000 + self._made)
            meta.setdefault("creationTimestamp", iso(3600))
            obj = {"apiVersion": version, "kind": kind, **obj}
            self.objects.setdefault((version, plural), {})[(meta.get("namespace", ""), meta["name"])] = obj
            self._lists.clear()
        return obj

    def happens(self, what: str, plural: str, obj: dict) -> None:
        """Something changed: whoever watches is told (``what``: ADDED, MODIFIED, DELETED)."""
        where = (obj.get("metadata") or {}).get("namespace", "")
        for kind, namespace, events in self.watching:
            if kind == plural and namespace in ("", where):
                events.put({"type": what, "object": copy.deepcopy(obj)})

    def get(self, version: str, plural: str, name: str, namespace: str = "") -> dict | None:
        return self.objects.get((version, plural), {}).get((namespace, name))

    def namespace(self, name: str) -> None:
        if not self.get("v1", "namespaces", name):
            self.add("v1", "namespaces", {"metadata": {"name": name}, "status": {"phase": "Active"}})

    def node(self, name: str = "node-1") -> None:
        self.add("v1", "nodes", {
            "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name}},
            "status": {"conditions": [{"type": "Ready", "status": "True", "lastTransitionTime": iso(90000)}],
                       "allocatable": {"cpu": "8", "memory": "32Gi", "pods": "110"},
                       "capacity": {"cpu": "8", "memory": "32Gi", "pods": "110"},
                       "nodeInfo": {"kubeletVersion": self.version}}})
        self.add("coordination.k8s.io/v1", "leases", {
            "metadata": {"name": name, "namespace": "kube-node-lease"}, "spec": {"holderIdentity": name, "renewTime": iso(2)[:-1] + ".000000Z"}})

    def workload(self, ns: str, name: str, *, replicas: int = 2, image: str = "", dies: str = "", env: list | None = None,
                 memory: str = "256Mi", service: bool = True, node: str = "node-1", history: int = 0) -> None:
        """A Deployment with its ReplicaSet, its pods, a Service and endpoints. ``dies``: why its pods keep ending
        ("OOMKilled", "Error"), or what they wait in ("ImagePullBackOff")."""
        self.namespace(ns)
        labels, owner_rs = {"app": name}, f"{name}-7c9d8f6b5"
        container = {"name": "app", "image": image or f"{name}:1", "ports": [{"containerPort": 8080}], "env": env or [],
                     "resources": {"limits": {"memory": memory}, "requests": {"memory": "64Mi", "cpu": "50m"}}}
        template = {"metadata": {"labels": labels}, "spec": {"containers": [container]}}
        waiting = dies in ("ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError")
        ready = 0 if dies else replicas
        dep = self.add("apps/v1", "deployments", {
            "metadata": {"name": name, "namespace": ns, "labels": labels, "generation": 1,
                         "annotations": {"deployment.kubernetes.io/revision": "1"}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": labels}, "template": template,
                     "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}},
            "status": {"observedGeneration": 1, "replicas": replicas, "updatedReplicas": replicas, "readyReplicas": ready,
                       "availableReplicas": ready, "conditions": [
                           {"type": "Available", "status": "False" if dies else "True", "lastTransitionTime": iso(900)},
                           {"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable", "lastUpdateTime": iso(900)}]}})
        rs = self.add("apps/v1", "replicasets", {
            "metadata": {"name": owner_rs, "namespace": ns, "labels": {**labels, "pod-template-hash": "7c9d8f6b5"},
                         "annotations": {"deployment.kubernetes.io/revision": "1"},
                         "ownerReferences": [_owner("Deployment", dep)]},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {**labels, "pod-template-hash": "7c9d8f6b5"}},
                     "template": template}, "status": {"replicas": replicas, "readyReplicas": ready}})
        for n in range(history):  # the revisions Kubernetes keeps
            self.add("apps/v1", "replicasets", {
                "metadata": {"name": f"{name}-old{n}", "namespace": ns, "labels": {**labels, "pod-template-hash": f"old{n}"},
                             "annotations": {"deployment.kubernetes.io/revision": str(n)}, "ownerReferences": [_owner("Deployment", dep)],
                             "creationTimestamp": iso(86400 * (n + 2))},
                "spec": {"replicas": 0, "selector": {"matchLabels": {**labels, "pod-template-hash": f"old{n}"}}, "template": template},
                "status": {"replicas": 0}})
        for i in range(replicas):
            self.pod(ns, f"{owner_rs}-{made_up(i)}", rs, template, dies=dies, node=node, waiting=waiting)
        if service:
            self.add("v1", "services", {"metadata": {"name": name, "namespace": ns},
                                        "spec": {"selector": labels, "clusterIP": "10.0.0.9", "ports": [{"port": 80, "targetPort": 8080}]}})
            self.add("discovery.k8s.io/v1", "endpointslices", {
                "metadata": {"name": f"{name}-x1", "namespace": ns, "labels": {"kubernetes.io/service-name": name}},
                "addressType": "IPv4", "ports": [{"port": 8080}],
                "endpoints": [{"addresses": [f"10.1.0.{i % 250}"], "conditions": {"ready": not dies, "serving": not dies},
                               "targetRef": {"kind": "Pod", "namespace": ns, "name": f"{owner_rs}-{made_up(i)}"}} for i in range(replicas)]})

    def stateful(self, ns: str, name: str, *, replicas: int = 3, image: str = "postgres:16", memory: str = "512Mi") -> None:
        """A StatefulSet with its pods, all of them well."""
        self.namespace(ns)
        labels = {"app": name}
        template = {"metadata": {"labels": labels}, "spec": {"containers": [
            {"name": "app", "image": image, "resources": {"limits": {"memory": memory}, "requests": {"memory": "64Mi", "cpu": "50m"}}}]}}
        sts = self.add("apps/v1", "statefulsets", {
            "metadata": {"name": name, "namespace": ns, "labels": labels, "generation": 1},
            "spec": {"replicas": replicas, "serviceName": name, "selector": {"matchLabels": labels}, "template": template,
                     "updateStrategy": {"type": "RollingUpdate", "rollingUpdate": {"partition": 0}}},
            "status": {"observedGeneration": 1, "replicas": replicas, "readyReplicas": replicas, "updatedReplicas": replicas,
                       "availableReplicas": replicas, "currentRevision": f"{name}-1", "updateRevision": f"{name}-1"}})
        for i in range(replicas):
            self.pod(ns, f"{name}-{i}", sts, template)

    def pod(self, ns: str, name: str, owner: dict, template: dict, *, dies: str = "", node: str = "node-1", waiting: bool = False) -> None:
        c = template["spec"]["containers"][0]
        state = ({"waiting": {"reason": dies, "message": f"Back-off pulling image \"{c['image']}\""}} if waiting else
                 {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off 5m0s restarting failed container"}} if dies else
                 {"running": {"startedAt": iso(3000)}})
        last = {"terminated": {"reason": dies, "exitCode": 137 if dies == "OOMKilled" else 1, "startedAt": iso(400),
                               "finishedAt": iso(300)}} if dies and not waiting else {}
        self.add("v1", "pods", {
            "metadata": {"name": name, "namespace": ns, "labels": dict(owner["spec"]["selector"]["matchLabels"]),
                         "ownerReferences": [_owner(owner["kind"], owner)], "creationTimestamp": iso(3100)},
            "spec": {"nodeName": node, "containers": copy.deepcopy(template["spec"]["containers"])},
            "status": {"phase": "Pending" if waiting else "Running", "podIP": "10.1.0.9", "startTime": iso(3100), "conditions": [
                {"type": "PodScheduled", "status": "True"}, {"type": "Ready", "status": "False" if dies else "True",
                                                             "lastTransitionTime": iso(300)}],
                "containerStatuses": [{"name": c["name"], "image": c["image"], "imageID": "" if waiting else "sha256:1", "ready": not dies, "started": not dies,
                                       "restartCount": 5 if dies and not waiting else 0, "state": state, "lastState": last}]}})

    def with_prometheus(self, answer) -> None:
        """A Prometheus in the cluster. ``answer``: (path, params) -> the ``data`` of its answer, or None for "no data"."""
        self.prom = answer
        self.namespace("monitoring")
        self.add("v1", "services", {"metadata": {"name": "prometheus", "namespace": "monitoring",
                                                 "labels": {"app.kubernetes.io/name": "prometheus"}},
                                    "spec": {"clusterIP": "10.0.0.7", "ports": [{"name": "http", "port": 9090}]}})

    # ── how it is reached ──

    def context(self, name: str = "pretend", user: dict | None = None, server: str = "", namespace: str = "", ca: bool = True) -> dict:
        cluster = {"server": server or self.url}
        if self.ca and ca:
            cluster["certificate-authority"] = self.ca
        return {"name": name, "cluster": cluster, "user": {"token": "pretend-token"} if user is None else user, "namespace": namespace}

    def write_kubeconfig(self, file: str, contexts: list[dict], current: str | None = None) -> str:
        path = self.folder / file
        path.write_text(json.dumps({
            "apiVersion": "v1", "kind": "Config", "preferences": {},
            "current-context": contexts[0]["name"] if current is None and contexts else current or "",
            "clusters": [{"name": f"c-{c['name']}", "cluster": c["cluster"]} for c in contexts],
            "users": [{"name": f"u-{c['name']}", "user": c["user"]} for c in contexts],
            "contexts": [{"name": c["name"], "context": {"cluster": f"c-{c['name']}", "user": f"u-{c['name']}",
                                                         **({"namespace": c["namespace"]} if c["namespace"] else {})}}
                         for c in contexts]}), encoding="utf-8")
        return str(path)

    def program(self, name: str, python: str) -> Path:
        """A command on the PATH of the program under test, written in Python."""
        script = self.bin / f"{name}-body.py"
        script.write_text(python, encoding="utf-8")
        if os.name == "nt":
            path = self.bin / f"{name}.cmd"
            path.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        else:
            path = self.bin / name
            path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            path.chmod(0o755)
        return path

    # ── the program ──

    def env(self, **more: str | None) -> dict[str, str]:
        """An environment made from nothing: the machine's own settings, clouds, keys and clusters stay out of it."""
        kept = {k: v for k, v in os.environ.items() if k.upper() in (
            "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "LANG", "LC_ALL")}
        system = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")] if os.name == "nt" else ["/usr/bin", "/bin"]
        env = {**kept, "PATH": os.pathsep.join([str(self.bin), *system]), "HOME": str(self.home), "USERPROFILE": str(self.home),
               "APPDATA": str(self.home / "AppData"), "LOCALAPPDATA": str(self.home / "AppData"), "TMPDIR": str(self.folder / "tmp"),
               "TEMP": str(self.folder / "tmp"), "TMP": str(self.folder / "tmp"), "KUBECONFIG": self.kubeconfig,
               "SNIFFDOG_HOME": str(self.sniffdog_home), "SNIFFDOG_TELEMETRY": "off", "SNIFFDOG_TELEMETRY_URL": "",
               "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring", "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
               "NO_PROXY": "127.0.0.1,localhost", "COLUMNS": "100"}
        for k, v in more.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = str(v)
        return env

    def sniffdog(self, *args: str, input: str = "", timeout: float = 60, cwd: str | None = None, **env: str | None) -> Ran:
        """Run ``sniffdog <args>`` as a process of its own; its output is a pipe."""
        started = time.monotonic()
        p = subprocess.run([*command(), *args], input=input.encode(), capture_output=True, timeout=timeout,
                           env=self.env(**env), cwd=cwd or str(self.home))
        return Ran(p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace"), time.monotonic() - started)

    def start(self, *args: str, module: str = "sniffdog.cli", **env: str | None) -> subprocess.Popen:
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        return subprocess.Popen([*command(module), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=self.env(**env), cwd=str(self.home), **flags)


def command(module: str = "sniffdog.cli") -> list[str]:
    """How the installed command starts it. Not ``python -m``: these tests also run against the compiled modules of a release,
    and Python can't start those that way."""
    return [sys.executable, "-c", f"import sys; sys.argv[0] = 'sniffdog'; from {module} import main; sys.exit(main())"]


def _owner(kind: str, obj: dict) -> dict:
    return {"apiVersion": obj["apiVersion"], "kind": kind, "name": obj["metadata"]["name"], "uid": obj["metadata"]["uid"],
            "controller": True, "blockOwnerDeletion": True}


def _certificate(folder: Path) -> tuple[str, str]:
    """A certificate for 127.0.0.1 that only its own file vouches for."""
    import datetime as dt
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pretend")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, hashes.SHA256()))
    crt, pem = folder / "ca.crt", folder / "tls.key"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(crt), str(pem)


# ── the server ───────────────────────────────────────────────────────────────

class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    cluster: Pretend

    def handle_error(self, request, client_address) -> None:
        pass  # a client that went away


def _status(code: int, reason: str, message: str) -> dict:
    return {"kind": "Status", "apiVersion": "v1", "status": "Failure", "message": message, "reason": reason, "code": code}


def _matches(labels: dict, selector: str) -> bool:
    for part in filter(None, re.split(r",(?![^(]*\))", selector)):
        m = re.match(r"^\s*([^\s=!]+)\s*(==|=|!=| in | notin )\s*(.*)$", part)
        if m is None:
            key = part.strip()
            if key.startswith("!") == (key.lstrip("!") in labels):
                return False
            continue
        key, op, value = m[1], m[2].strip(), m[3].strip()
        have = labels.get(key)
        wanted = [v.strip() for v in value.strip("()").split(",")]
        if (op in ("=", "==", "in")) != (have in wanted):
            return False
    return True


def _field(obj: dict, path: str):
    for part in path.split("."):
        obj = (obj or {}).get(part)
    return obj or ""


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Server

    def date_time_string(self, timestamp=None) -> str:
        return super().date_time_string(time.time() + self.server.cluster.ahead if timestamp is None else timestamp)

    def log_message(self, *args) -> None:
        pass

    def _send(self, code: int, body, headers: dict | None = None) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        if len(data) > 128 * 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):  # as the API server does
            data, headers = gzip.compress(data, 1), {**(headers or {}), "Content-Encoding": "gzip"}
        self.server.cluster.sent += len(data)
        for k, v in {"Content-Type": "application/json", **(headers or {})}.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        c = self.server.cluster
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        url = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        c.asked.append((self.command, self.path))
        c.login = self.headers.get("Authorization", "")
        if c.delay:
            c._closed.wait(c.delay)
        answer = c.fault(self.command, self.path) if c.fault else None
        if answer == "hang":
            c._closed.wait(600)
            self.close_connection = True
            return
        if answer == "cut":
            self.close_connection = True
            self.connection.close()
            return
        if answer:
            return self._send(*answer)
        if url.path.startswith("/api/v1/namespaces/monitoring/services/") and "/proxy/" in url.path and c.prom:
            if not c.may("get" if self.command == "GET" else "create", "", "services/proxy", "monitoring"):
                return self._send(403, _status(403, "Forbidden", 'services "prometheus:9090" is forbidden: User "dev" cannot get '
                                                                 'resource "services/proxy" in API group "" in the namespace "monitoring"'))
            c.prom_headers = dict(self.headers.items())
            return self._prometheus(c, url.path.split("/proxy", 1)[1], params, raw)
        if self.command == "GET" and params.get("watch", "").lower() in ("1", "true"):
            return self._stream(c, PATH.match(url.path), params)
        self._send(*self._api(c, url.path, params, json.loads(raw) if raw else None))

    def _stream(self, c: Pretend, m, params: dict) -> None:
        if not c.may("watch", m["group"] or "", m["plural"], m["ns"] or ""):
            return self._send(403, _status(403, "Forbidden", f'{m["plural"]} is forbidden: User "dev" cannot watch it'))
        events: queue.Queue = queue.Queue()
        small = zlib.compressobj(wbits=31) if c.compress_streams and "gzip" in self.headers.get("Accept-Encoding", "") else None
        self.send_response(200)
        for k, v in {"Content-Type": "application/json", "Transfer-Encoding": "chunked", **({"Content-Encoding": "gzip"} if small else {})}.items():
            self.send_header(k, v)
        self.end_headers()
        c.watching.append((m["plural"], m["ns"] or "", events))
        until = time.monotonic() + float(params.get("timeoutSeconds") or 60)
        while not c._closed.is_set() and time.monotonic() < until:
            try:
                data = json.dumps(events.get(timeout=0.2)).encode() + b"\n"
            except queue.Empty:
                continue
            data = small.compress(data) + small.flush(zlib.Z_SYNC_FLUSH) if small else data
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.write(b"0\r\n\r\n")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

    def _prometheus(self, c: Pretend, path: str, params: dict, raw: bytes) -> None:
        if raw:
            params = {**params, **dict(urllib.parse.parse_qsl(raw.decode()))}
        answer = c.prom(path, params)
        if isinstance(answer, tuple):
            return self._send(*answer)
        empty = {"resultType": "matrix" if path.endswith("query_range") else "vector", "result": []}
        self._send(200, {"status": "success", "data": empty if answer is None else answer})

    def _api(self, c: Pretend, path: str, params: dict, body) -> tuple:
        if path == "/version":
            return 200, {"major": "1", "minor": "33", "gitVersion": c.version, "platform": "linux/amd64"}
        if path in ("/healthz", "/livez", "/readyz"):
            return 200, b"[+]ping ok\n[+]etcd ok\n[+]poststarthook/start-apiextensions-controllers ok\nreadyz check passed\n" if "verbose" in params else b"ok"
        if path == "/api":
            return 200, {"kind": "APIVersions", "versions": ["v1"]}
        if path == "/apis":
            groups: dict[str, list[str]] = {}
            for gv in KINDS:
                if "/" in gv:
                    groups.setdefault(gv.split("/")[0], []).append(gv)
            return 200, {"kind": "APIGroupList", "apiVersion": "v1", "groups": [
                {"name": g, "versions": [{"groupVersion": v, "version": v.split("/")[1]} for v in vs],
                 "preferredVersion": {"groupVersion": vs[0], "version": vs[0].split("/")[1]}} for g, vs in groups.items()]}
        gv = path.removeprefix("/apis/").removeprefix("/api/")
        if gv in KINDS:
            return 200, {"kind": "APIResourceList", "groupVersion": gv, "resources": [
                {"name": plural, "singularName": kind.lower(), "namespaced": spaced, "kind": kind, "shortNames": SHORT.get(plural, []),
                 "verbs": ["create", "delete", "get", "list", "patch", "update", "watch"]} for plural, (kind, spaced) in KINDS[gv].items()]}
        if path.startswith("/apis/authorization.k8s.io/v1/self"):
            if path.endswith("selfsubjectrulesreviews"):
                return 201, {"status": {"resourceRules": [], "nonResourceRules": [], "incomplete": True}}
            a = ((body or {}).get("spec") or {}).get("resourceAttributes") or {}
            what = a.get("resource", "") + (f"/{a['subresource']}" if a.get("subresource") else "")
            allowed = bool(c.may(a.get("verb", ""), a.get("group", ""), what, a.get("namespace", "")))
            return 201, {"kind": "SelfSubjectAccessReview", "spec": (body or {}).get("spec"), "status": {"allowed": allowed}}
        m = PATH.match(path)
        version = (m["core"] or f"{m['group']}/{m['version']}") if m else ""
        unknown = 404, _status(404, "NotFound", "the server could not find the requested resource")
        if not m:
            return unknown
        ns, name, sub = m["ns"] or "", m["name"] or "", m["sub"] or ""
        group = m["group"] or ""
        verb = {"GET": "get" if name else "list", "POST": "create", "PATCH": "patch", "PUT": "update", "DELETE": "delete"}[self.command]
        if not c.may(verb, group, m["plural"] + (f"/{sub.split('/')[0]}" if sub else ""), ns):
            where = f' in the namespace "{ns}"' if ns else " at the cluster scope"
            what = f'{m["plural"]}{"." + group if group else ""} {chr(34) + name + chr(34) + " " if name else ""}is forbidden'
            return 403, _status(403, "Forbidden", f'{what}: User "dev" cannot {verb} resource "{m["plural"]}" in API group "{group}"{where}')
        if m["plural"] not in KINDS.get(version, {}):  # rights come first: without them nobody learns what exists
            return unknown
        with c.lock:
            return self._do(c, version, m["plural"], KINDS[version][m["plural"]][0], ns, name, sub, params, body)

    def _do(self, c: Pretend, version: str, plural: str, kind: str, ns: str, name: str, sub: str, params: dict, body) -> tuple:
        store = c.objects.setdefault((version, plural), {})
        gone = 404, _status(404, "NotFound", f'{plural} "{name}" not found')
        if self.command == "GET" and not name:
            return self._list(c, store, version, plural, kind, ns, params)
        if self.command == "POST" and not sub:
            obj = {**body, "apiVersion": version, "kind": kind}
            meta = obj.setdefault("metadata", {})
            meta.setdefault("name", f"{meta.get('generateName', 'x-')}{c._made}")
            if ns:
                meta["namespace"] = ns
            if (ns, meta["name"]) in store:
                return 409, _status(409, "AlreadyExists", f'{plural} "{meta["name"]}" already exists')
            meta["creationTimestamp"] = iso()
            return 201, obj if params.get("dryRun") else c.add(version, plural, obj)
        obj = store.get((ns, name))
        if obj is None:
            return gone
        if sub == "log":
            said = c.logs.get(f"{ns}/{name}", "ready\n")
            return 200, said if isinstance(said, bytes) else said.encode(), {"Content-Type": "text/plain"}
        if self.command == "GET":
            return 200, obj
        if self.command == "DELETE":
            if not params.get("dryRun") and (body or {}).get("dryRun") is None:
                del store[(ns, name)]
                c._lists.clear()
            return 200, {"kind": "Status", "status": "Success"}
        new = body if self.command == "PUT" else _patched(copy.deepcopy(obj), body, self.headers.get("Content-Type", ""))
        if isinstance(new, str):
            return 422, _status(422, "Invalid", new)
        if params.get("dryRun"):
            return 200, new
        new["metadata"]["generation"] = (obj["metadata"].get("generation") or 1) + (new.get("spec") != obj.get("spec"))
        return 200, c.add(version, plural, new)

    def _list(self, c: Pretend, store: dict, version: str, plural: str, kind: str, ns: str, params: dict) -> tuple:
        wanted = (plural, version, ns, params.get("labelSelector", ""), params.get("fieldSelector", ""))
        rows = c._lists.get(wanted)
        if rows is None:
            rows = [o for (space, _), o in sorted(store.items()) if not ns or space == ns]
            if wanted[3]:
                rows = [o for o in rows if _matches(o["metadata"].get("labels") or {}, wanted[3])]
            for part in filter(None, wanted[4].split(",")):
                key, _, value = part.partition("!=" if "!=" in part else "=")
                rows = [o for o in rows if (str(_field(o, key.strip())) == value.lstrip("=")) != ("!=" in part)]
            c._lists[wanted] = rows = [json.dumps(o).encode() for o in rows]
        start, limit = int(params.get("continue") or 0), int(params.get("limit") or 0)
        page = rows[start:start + limit] if limit else rows
        more = {"continue": str(start + limit), "remainingItemCount": len(rows) - start - limit} if limit and start + limit < len(rows) else {}
        head = json.dumps({"kind": f"{kind}List", "apiVersion": version, "metadata": {"resourceVersion": str(1000 + c._made), **more}})
        return 200, head[:-1].encode() + b', "items": [' + b", ".join(page) + b"]}"


def _patched(obj: dict, patch, content_type: str):
    """The object after a merge, strategic merge (containers and env by name) or JSON patch; a string: why it is refused."""
    if isinstance(patch, list):
        for op in patch:
            *parents, last = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].strip("/").split("/")]
            at = obj
            for p in parents:
                at = at[int(p)] if isinstance(at, list) else at.setdefault(p, {}) if op["op"] == "add" else at.get(p)
                if at is None:
                    return f"the path {op['path']} does not exist"
            key = (len(at) if last == "-" else int(last)) if isinstance(at, list) else last
            have = (at[key] if key < len(at) else None) if isinstance(at, list) else at.get(key)
            if op["op"] == "test":
                if have != op.get("value"):
                    return f"testing path {op['path']} value failed"
            elif op["op"] == "remove":
                del at[key]
            elif isinstance(at, list) and op["op"] == "add":
                at.insert(key, op["value"])
            else:
                at[key] = op["value"]
        return obj
    return _merge(obj, patch, "strategic" in content_type)


def _merge(old, new, strategic: bool):
    if not isinstance(new, dict) or not isinstance(old, dict):
        if strategic and isinstance(new, list) and isinstance(old, list) and new and all(isinstance(x, dict) and "name" in x for x in new):
            out = {x["name"]: x for x in old if isinstance(x, dict) and "name" in x}
            for x in new:
                if x.get("$patch") == "delete":
                    out.pop(x["name"], None)
                else:
                    out[x["name"]] = _merge(out.get(x["name"], {}), x, True)
            return list(out.values())
        return new
    out = dict(old)
    for k, v in new.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = _merge(out.get(k, {} if isinstance(v, dict) else [] if isinstance(v, list) else None), v, strategic)
    return out


def main() -> None:
    import argparse

    p = argparse.ArgumentParser(description="A pretend cluster: a healthy shop, and payments, which keeps running out of memory.")
    p.add_argument("--tls", action="store_true")
    p.add_argument("--port", type=int, default=0)
    given = p.parse_args()
    with Pretend(tls=given.tls, port=given.port) as c:
        c.node()
        c.workload("shop", "checkout")
        c.workload("shop", "cart")
        c.workload("shop", "payments", dies="OOMKilled")
        print(f"KUBECONFIG={c.kubeconfig}\nserver: {c.url}", flush=True)
        try:
            c._closed.wait()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
