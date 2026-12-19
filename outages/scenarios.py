"""Each outage: the write-up, how it is rebuilt, how the damage is confirmed without Sniffdog, and what counts as found."""
import json, os, time
from common import apply, kubectl, ok, pods, node_names, wait, out

HANG = "import socket,time\ns=socket.create_server(('',8443))\nheld=[]\nwhile True: held.append(s.accept()[0])"
FLOOD = """import os,random,socket,time
dns=open('/etc/resolv.conf').read().split('nameserver ')[1].split()[0]
socks=[socket.socket(socket.AF_INET,socket.SOCK_DGRAM) for _ in range(64)]
for s in socks: s.setblocking(False)
n=0
while True:
    for s in socks:
        n+=1; host=f'item{random.getrandbits(48):x}'
        q=os.urandom(2)+b'\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00'+bytes([len(host)])+host.encode()+b'\\x07example\\x03com\\x00\\x00\\x01\\x00\\x01'
        try: s.sendto(q,(dns,53))
        except OSError: pass
        try:
            while True: s.recv(4096)
        except OSError: pass
"""
GROW = "import os,time\nkept=[]\nwhile len(kept)<30:\n    kept.append(os.urandom(100*1024*1024)); time.sleep(1)\ntime.sleep(1e9)"


def meta(name, ns=None): return {"name": name, **({"namespace": ns} if ns else {})}


def ns(*names): return [{"apiVersion": "v1", "kind": "Namespace", "metadata": meta(n)} for n in names]


def deployment(namespace, name, replicas=1, image="registry.k8s.io/pause:3.9", command=None, resources=None, spread=False, **spec):
    c = {"name": "app", "image": image, **({"command": command} if command else {}), **({"resources": resources} if resources else {})}
    if spread:
        spec["topologySpreadConstraints"] = [{"maxSkew": 1, "topologyKey": "kubernetes.io/hostname", "whenUnsatisfiable": "DoNotSchedule",
                                              "labelSelector": {"matchLabels": {"app": name}}}]
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(name, namespace), "spec": {
        "replicas": replicas, "selector": {"matchLabels": {"app": name}}, "template": {
            "metadata": {"labels": {"app": name}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [c], **spec}}}}


def rollout(namespace, name): kubectl("-n", namespace, "rollout", "status", f"deploy/{name}", "--timeout=240s")


class Dns:
    source = "https://github.com/zalando-incubator/kubernetes-on-aws/blob/dev/docs/postmortems/jan-2019-dns-outage.md"
    what = "A burst of lookups runs CoreDNS out of memory, and every name in the cluster stops resolving (Zalando, January 2019)"
    differs = "CoreDNS's memory limit is 32Mi here, not 100Mi: a test machine cannot send as many lookups as a shop's traffic"
    cause = [r"coredns|cluster dns", r"oomkilled|out of memory|memory limit"]
    symptom = [r"coredns|cluster dns"]

    def setup(self):
        kubectl("-n", "kube-system", "set", "resources", "deploy/coredns", "--limits=memory=32Mi", "--requests=memory=32Mi")
        rollout("kube-system", "coredns")
        apply(ns("shop") + [deployment("shop", "web", 2), deployment("shop", "aggregator", 0, "python:3.12-alpine", ["python", "-c", FLOOD]),
                            deployment("shop", "probe", 1, "python:3.12-alpine", ["sleep", "1000000"])])
        rollout("shop", "web"); rollout("shop", "probe")

    def plant(self): kubectl("-n", "shop", "scale", "deploy/aggregator", "--replicas=8")

    def damage(self):
        killed = [p["metadata"]["name"] for p in pods("kube-system", "k8s-app=kube-dns") for c in p["status"].get("containerStatuses") or []
                  if any(((c.get(k) or {}).get("terminated") or {}).get("reason") == "OOMKilled" for k in ("state", "lastState"))]
        lookup = ok("-n", "shop", "exec", "deploy/probe", "--", "python", "-c", "import socket;socket.getaddrinfo('kubernetes.default.svc.cluster.local.',443)", timeout=40)
        return len(killed) >= 2 and not lookup and f"both CoreDNS pods OOMKilled ({', '.join(killed)}); a lookup from another pod fails"


class Webhook:
    source = "https://web.archive.org/web/20230321015918/https://blog.jetstack.io/blog/gke-webhook-outage/"
    what = "A policy webhook stops answering, and the API server can no longer save anything (Jetstack, September 2019)"
    differs = "The original also hit a control plane upgrade and node auto-repair on GKE, which a test cluster has no equal for"
    cause = [r"opa-validating-webhook|webhook", r"opa", r"not answer|no answer|not respond|unresponsive|tim(ed|es|ing) out|timeout|can.?t be reached|unreachable|deadline"]
    symptom = [r"webhook|admission|not ?ready|api server"]
    now = [r"is likely not answering|has stopped answering|is not answering"]

    def setup(self):
        apply(ns("opa", "shop") + [deployment("shop", "web", 2), deployment("opa", "opa", 1, "python:3.12-alpine", ["python", "-c", HANG]),
              {"apiVersion": "v1", "kind": "Service", "metadata": meta("opa", "opa"), "spec": {"selector": {"app": "opa"}, "ports": [{"port": 443, "targetPort": 8443}]}}])
        rollout("shop", "web"); rollout("opa", "opa")

    def plant(self):
        apply([{"apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingWebhookConfiguration", "metadata": meta("opa-validating-webhook"),
                "webhooks": [{"name": "validating-webhook.openpolicyagent.org", "admissionReviewVersions": ["v1"], "sideEffects": "None",
                              "failurePolicy": "Fail", "timeoutSeconds": 10,
                              "rules": [{"operations": ["CREATE", "UPDATE"], "apiGroups": ["*"], "apiVersions": ["*"], "resources": ["*"]}],
                              "clientConfig": {"service": {"name": "opa", "namespace": "opa"}}}]}])

    def damage(self):
        ok("-n", "shop", "rollout", "restart", "deploy/web", timeout=60)
        r = out("-n", "shop", "create", "configmap", "probe", timeout=60)
        return r.returncode != 0 and "webhook" in r.stderr and "a new ConfigMap is refused: " + r.stderr.strip()[-200:]


class Label:
    source = "https://www.reddit.com/r/RedditEng/comments/11xx5o0/you_broke_reddit_the_piday_outage/"
    what = "An upgrade removes a node label that the network's route reflectors were chosen by, and pods lose each other (Reddit, March 2023)"
    differs = "The label is removed by hand here; at Reddit the upgrade to Kubernetes 1.24 removed it"
    cause = [r"node-role\.kubernetes\.io/master|route.?reflector|bgp.?peer"]
    symptom = [r"calico|network|dns|cannot reach|can.?t reach|connect"]
    cni = False

    def setup(self):
        kubectl("apply", "--server-side", "-f", "https://raw.githubusercontent.com/projectcalico/calico/v3.29.7/manifests/calico.yaml")
        kubectl("-n", "kube-system", "rollout", "status", "ds/calico-node", "--timeout=420s")
        cp = next(n for n in node_names() if "control-plane" in n)
        kubectl("label", "node", cp, "node-role.kubernetes.io/master=", "--overwrite")
        kubectl("annotate", "node", cp, "projectcalico.org/RouteReflectorClusterID=244.0.0.1", "--overwrite")
        crd = "crd.projectcalico.org/v1"
        master = "has(node-role.kubernetes.io/master)"  # reflectors among themselves, and every other node to them
        apply([{"apiVersion": crd, "kind": "BGPPeer", "metadata": meta("rr-mesh"), "spec": {
                   "nodeSelector": master, "peerSelector": master}},
               {"apiVersion": crd, "kind": "BGPPeer", "metadata": meta("peer-with-route-reflectors"), "spec": {
                   "nodeSelector": "!" + master, "peerSelector": master}},
               {"apiVersion": crd, "kind": "BGPConfiguration", "metadata": meta("default"), "spec": {
                   "nodeToNodeMeshEnabled": False, "asNumber": 64512, "logSeverityScreen": "Info"}}])
        rollout("kube-system", "coredns")
        apply(ns("shop") + [deployment("shop", "web", 2, "python:3.12-alpine", ["python", "-m", "http.server", "8080"], spread=True)])
        rollout("shop", "web")
        wait(lambda: self.across(), 240, "pods on different nodes reach each other before the outage")

    def across(self):
        p = pods("shop", "app=web")
        if len(p) != 2 or p[0]["spec"].get("nodeName") == p[1]["spec"].get("nodeName"): return False
        return all(ok("-n", "shop", "exec", a["metadata"]["name"], "--", "wget", "-q", "-T", "4", "-O", "/dev/null", f"http://{b['status']['podIP']}:8080/", timeout=20)
                   for a, b in (p, p[::-1]))

    def plant(self):
        cp = next(n for n in node_names() if "control-plane" in n)
        kubectl("label", "node", cp, "node-role.kubernetes.io/master-")

    def damage(self): return not self.across() and not self.across() and "pods on different nodes can no longer reach each other"


class Memory:
    source = "https://www.tibobeijen.nl/2019/02/01/learning-from-kubernetes-cluster-failure/"
    what = "An alerting tool with no memory limit eats its nodes' memory (NU.nl, February 2019)"
    differs = "The kubelet steps in at about 2 GiB used here, so nodes come under memory pressure and evict pods, where the original nodes went NotReady"
    cause = [r"elastalert", r"memory"]
    symptom = [r"memory ?pressure|evict|memory"]
    evict = True

    def setup(self):
        apply(ns("shop", "logging") + [deployment("shop", "web", 4), deployment("logging", "elastalert", 0, "python:3.12-alpine", ["python", "-c", GROW])])
        rollout("shop", "web")

    def plant(self): kubectl("-n", "logging", "scale", "deploy/elastalert", "--replicas=1")

    def damage(self):
        under = [n["metadata"]["name"] for n in json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
                 if any(c["type"] == "MemoryPressure" and c["status"] == "True" for c in n["status"]["conditions"])]
        gone = [p["metadata"]["name"] for p in pods("logging", "app=elastalert") if p["status"].get("reason") == "Evicted"]
        return bool(under and gone) and f"{', '.join(under)} under memory pressure; evicted: {', '.join(gone)}"


class Priority:
    source = "https://grafana.com/blog/2019/07/24/how-a-production-outage-was-caused-using-kubernetes-pod-priorities/"
    what = "A new default priority lets a new cluster push out the production one, pod after pod (Grafana Labs, July 2019)"
    differs = "Three small pods a side instead of real Cortex clusters, and no customers' writes to lose"
    cause = [r"preempt", r"cortex-prod", r"cortex-new|medium|higher.priority"]
    symptom = [r"cortex-(prod|new)", r"pending|unschedul|insufficient|no node|can.?t be scheduled|preempt"]

    def setup(self):
        n = next(x for x in json.loads(kubectl("get", "nodes", "-o", "json"))["items"] if "control-plane" not in x["metadata"]["name"])
        cpu = n["status"]["allocatable"]["cpu"]; cores = int(cpu[:-1]) / 1000 if cpu.endswith("m") else float(cpu)
        self.res = {"requests": {"cpu": f"{int(cores * 400)}m"}}
        apply(ns("cortex-prod", "cortex-new") + [deployment("cortex-prod", "ingester", 3, resources=self.res)])
        rollout("cortex-prod", "ingester")
        apply([{"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass", "metadata": meta(n), "value": v, "globalDefault": n == "medium"}
               for n, v in (("high", 3000), ("medium", 2000), ("low", 1000))])
        self.old = {p["metadata"]["name"] for p in pods("cortex-prod", "app=ingester")}

    def plant(self): apply([deployment("cortex-new", "ingester", 3, resources=self.res)])

    def damage(self):
        now = pods("cortex-prod", "app=ingester")
        left = self.old & {p["metadata"]["name"] for p in now if not p["metadata"].get("deletionTimestamp")}
        waiting = [p["metadata"]["name"] for p in now if p["status"]["phase"] == "Pending"]
        return not left and bool(waiting) and f"all 3 production pods were pushed out; {len(waiting)} of their replacements cannot start"


ALL = {"dns": Dns, "webhook": Webhook, "label": Label, "memory": Memory, "priority": Priority}
