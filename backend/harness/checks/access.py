"""Certificates and access: images that cannot be pulled, pods the API refuses to create, missing ServiceAccounts,
unapproved certificate requests, cert-manager, expired CA bundles and x509 errors.

Left out on purpose: a wrong image name or tag (not a credentials problem: the rollout checks own it), quota refusals
(scheduling), and the certificates the cluster does not show: the leaf certificate a webhook server presents, the API
server's and the kubelets' own. Only the CA in a ``caBundle`` is readable from the API, so only that is checked.
"""

from __future__ import annotations

import base64
import binascii
import re
from datetime import datetime, timezone

from ..casualties import ts
from .base import Finding, Snapshot, check, condition, event_time, events_about, meta, name, namespace, spec, status

AREA = "access"
NEW = 300  # seconds before a new object counts as stuck
DAY = 86400


def _cut(text, n: int = 200) -> str:
    """One line, at most n characters; the middle goes, because the reason is usually at the end of an error."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n * 11 // 20] + "…" + text[-(n - n * 11 // 20 - 1) :]


def _span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return (
        f"{seconds // DAY} days"
        if seconds >= 2 * DAY
        else f"{seconds // 3600} h" if seconds >= 7200 else f"{seconds // 60} min" if seconds >= 120 else f"{seconds} s"
    )


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _age(snap: Snapshot, o: dict) -> float | None:
    born = ts(meta(o).get("creationTimestamp"))
    return None if born is None else snap.now - born


def _ref(kind: str, o: dict) -> str:
    return f"{kind}/{namespace(o)}/{name(o)}" if namespace(o) else f"{kind}/{name(o)}"


# ── images that cannot be pulled ─────────────────────────────────────────────

PULL_STATES = ("ErrImagePull", "ImagePullBackOff")


def _registry(image: str) -> str:
    first = image.split("/")[0]
    return first if "/" in image and ("." in first or ":" in first or first == "localhost") else "docker.io"


UNREACHABLE = (
    "dial tcp",
    "i/o timeout",
    "no such host",
    "connection refused",
    "tls handshake timeout",
    "network is unreachable",
    "no route to host",
    "connection reset by peer",
)


def _pull_kind(text: str) -> str:
    """What a pull error says: ratelimit, unreachable (the registry never answered: not about credentials), auth
    (credentials refused), unsure (private or misspelled: the registry will not say which), notfound (wrong name or
    tag), or "" when it says nothing useful. The network is tested before auth: containerd words a failed token fetch
    as "failed to authorize ... failed to fetch anonymous token ... dial tcp ... i/o timeout"."""
    t = text.lower()
    if "toomanyrequests" in t or "rate limit" in t or "too many requests" in t or re.search(r"\b429\b", t):
        return "ratelimit"
    if any(w in t for w in UNREACHABLE):
        return "unreachable"
    if "manifest unknown" in t or "not found" in t or "name unknown" in t:
        return "notfound"
    if "does not exist" in t:
        return "unsure"
    if re.search(r"\b40[13]\b", t) or any(
        w in t
        for w in (
            "unauthorized",
            "authentication required",
            "forbidden",
            "no basic auth credentials",
            "denied",
            "failed to authorize",
            "authorization failed",
        )
    ):
        return "auth"
    return ""


def _pull_groups(snap: Snapshot) -> dict[tuple[str, str], list[dict]]:
    """(registry, ratelimit|unreachable|auth|unsure) -> the pods that cannot pull from it, with what they said.
    Three checks share one pass."""
    if "pull_groups" not in snap.memo:
        snap.memo["pull_groups"] = _compute_pull_groups(snap)
    return snap.memo["pull_groups"]


def _compute_pull_groups(snap: Snapshot) -> dict[tuple[str, str], list[dict]]:
    accounts = {(namespace(a), name(a)): a for a in snap.get("serviceaccounts")}
    order = ("ratelimit", "auth", "unsure", "unreachable", "notfound")
    groups: dict[tuple[str, str], list[dict]] = {}
    for p in snap.get("pods"):
        age = _age(snap, p)
        if age is not None and age < NEW:
            continue
        statuses = (status(p).get("containerStatuses") or []) + (status(p).get("initContainerStatuses") or [])
        stuck = [c for c in statuses if ((c.get("state") or {}).get("waiting") or {}).get("reason") in PULL_STATES]
        if not stuck:
            continue
        events = events_about(
            snap,
            kind="Pod",
            name=name(p),
            namespace=namespace(p),
            reasons=("Failed", "BackOff", "ErrImagePull", "FailedToRetrieveImagePullSecret"),
        )
        texts = [(c, ((c.get("state") or {}).get("waiting") or {}).get("message") or "") for c in stuck]
        texts += [
            (None, e.get("message") or "")
            for e in events
            if e.get("reason") != "FailedToRetrieveImagePullSecret" and "image" in (e.get("message") or "").lower()
        ]
        kinds = {_pull_kind(t) for _, t in texts} - {""}
        kind = next((k for k in order if k in kinds), "")
        if not kind or kind == "notfound":
            continue
        c = stuck[0]
        containers = (spec(p).get("containers") or []) + (spec(p).get("initContainers") or [])
        image = (
            next((x.get("image") for x in containers if x.get("name") == c.get("name")), None) or c.get("image") or ""
        )
        sa = accounts.get((namespace(p), spec(p).get("serviceAccountName") or "default")) or {}
        secrets = [
            s.get("name")
            for s in (spec(p).get("imagePullSecrets") or []) + (sa.get("imagePullSecrets") or [])
            if s.get("name")
        ]
        missing = [e for e in events if e.get("reason") == "FailedToRetrieveImagePullSecret"]
        message = next((t for _, t in texts if _pull_kind(t) == kind), "")
        groups.setdefault((_registry(image), kind), []).append(
            {
                "pod": f"{namespace(p)}/{name(p)}",
                "ns": namespace(p),
                "name": name(p),
                "image": image,
                "secrets": secrets,
                "missing": missing[0].get("message") or "" if missing else "",
                "message": message,
            }
        )
    return groups


def _pods_evidence(items: list[dict]) -> list[str]:
    return [f"{i['pod']} ({_cut(i['image'], 70)}): {_cut(i['message'], 110)}" for i in items[:3]]


def _scope(items: list[dict]) -> dict:
    """namespaces and covers of a group of pods: all of them, not only the examples shown."""
    return {"namespaces": sorted({i["ns"] for i in items}), "covers": {f"{i['ns']}/pod/{i['name']}" for i in items}}


CLOUD = (  # (host test, who authorises pulls there, what that identity needs)
    (lambda h: ".dkr.ecr." in h, "the node's IAM role",
     "ecr:GetAuthorizationToken and read access to the repository (and the repository's policy must allow it, in the "
     "node's account and region)"),
    (lambda h: h == "gcr.io" or h.endswith(".gcr.io") or h.endswith(".pkg.dev"), "the node's service account",
     "the Artifact Registry Reader (or Storage Object Viewer) role and a read or cloud-platform access scope"),
    (lambda h: h.endswith((".azurecr.io", ".azurecr.us", ".azurecr.cn")), "the kubelet's managed identity",
     "the AcrPull role on the registry (for AKS: az aks update --attach-acr)"),
)  # fmt: skip


@check(AREA, needs=("pods",), rank=20)
def image_pull_denied(snap: Snapshot):
    """Pods whose registry refused them: no credentials, wrong or expired ones."""
    sa_read = "serviceaccounts" in snap.objects
    for (host, kind), items in _pull_groups(snap).items():
        if kind not in ("auth", "unsure"):
            continue
        secrets = sorted({s for i in items for s in i["secrets"]})
        gone = next((i["missing"] for i in items if i["missing"]), "")
        cloud = next((c for c in CLOUD if c[0](host)), None)
        first = items[0]
        step = (
            f"Create or fix the imagePullSecret for {host} in namespace {first['ns']} and reference it from the pods' "
            "ServiceAccount, and check the image name is spelled right."
        )
        if gone:
            m = re.search(r"\(([^)]+)\)", gone)
            who = m.group(1) if m else ", ".join(secrets)
            why = (
                f"The kubelet reports that the image pull secret {who} does not exist in the pod's namespace, so the "
                "pull goes out without credentials."
            )
        elif secrets:
            why = (
                f"They reference pull secret{'s' if len(secrets) > 1 else ''} {', '.join(secrets[:3])}: likely the "
                "login is wrong, expired, or has no access to this repository."
            )
            if ".dkr.ecr." in host:
                why += " ECR logins last 12 hours, so a pull secret made from `aws ecr get-login-password` goes stale."
        elif cloud:
            why = (
                f"Pulls from {host} are normally authorised by {cloud[1]}, which needs {cloud[2]}. A refusal is "
                "usually that identity lacking access (or a repository policy denying it), not a missing pull secret."
            )
            step = (
                f"Check what {cloud[1]} may do on the repository; a pull secret is the alternative if the node "
                "identity cannot be changed."
            )
        else:
            why = "These pods have no imagePullSecrets of their own" + (
                ", and their ServiceAccounts have none either, so they pull anonymously: likely a pull secret is "
                "missing."
                if sa_read
                else " (ServiceAccounts were not read, so whether they carry one is unknown)."
            )
        if kind == "unsure":
            why = (
                "The registry answers 'does not exist or may require authorization', which it says both for a "
                "private image without valid credentials and for a misspelled image name. " + why
            )
            title_end = "the registry refused access (credentials or a wrong image name)"
        else:
            title_end = "the registry refused access"
        yield Finding(
            "image_pull_denied",
            AREA,
            "broken",
            f"registry/{host}",
            f"{_plural(len(items), 'pod')} can't pull images from {host}: {title_end}",
            why,
            step,
            f"kubectl -n {first['ns']} describe pod {first['name']}",
            _pods_evidence(items),
            affects=len(items) - 1,
            **_scope(items),
        )


@check(AREA, needs=("pods",), rank=20)
def image_pull_rate_limited(snap: Snapshot):
    """Pods a registry is throttling: usually anonymous pulls from nodes that share one address."""
    for (host, kind), items in _pull_groups(snap).items():
        if kind != "ratelimit":
            continue
        first = items[0]
        yield Finding(
            "image_pull_rate_limited",
            AREA,
            "broken",
            f"registry/{host}",
            f"{_plural(len(items), 'pod')} can't pull images from {host}: the registry is rate limiting pulls",
            f"{host} limits pulls per client address, and anonymous clients are limited hardest. Nodes behind one NAT "
            "or gateway share one address, so a rollout or a node recycle uses the quota up for all of them.",
            "Make the pulls authenticated (an imagePullSecret with a registry account) or pull through a mirror or "
            "cache in your own registry; the pods retry by themselves once the limit resets.",
            f"kubectl -n {first['ns']} describe pod {first['name']}",
            _pods_evidence(items),
            affects=len(items) - 1,
            **_scope(items),
        )


@check(AREA, needs=("pods",), rank=20)
def image_registry_unreachable(snap: Snapshot):
    """Pods whose registry never answered: the nodes cannot reach it, so credentials are not the problem."""
    for (host, kind), items in _pull_groups(snap).items():
        if kind != "unreachable":
            continue
        first = items[0]
        yield Finding(
            "image_registry_unreachable",
            AREA,
            "broken",
            f"registry/{host}",
            f"{_plural(len(items), 'pod')} can't pull images from {host}: the registry can't be reached from the nodes",
            "The pull fails before the registry answers (connection timed out, refused, or the name does not resolve), "
            "so credentials are not the problem. Likely the nodes' outbound access: a firewall, NAT or proxy, DNS on "
            "the node, or the registry itself being down.",
            f"From a node (or a debug pod on it), try to reach {host} and resolve its name; check egress rules and "
            "the node's DNS and proxy settings.",
            f"kubectl -n {first['ns']} describe pod {first['name']}",
            _pods_evidence(items),
            affects=len(items) - 1,
            **_scope(items),
        )


# ── pods the API refuses to create ───────────────────────────────────────────

FORBIDDEN = {  # category -> (what, title end, next step)
    "psa": (
        "The namespace enforces a Pod Security Standard and the pod template breaks it, so every pod the controller "
        "tries to create is rejected.",
        "Pod Security Admission rejects them",
        "Make the pods comply (set the securityContext fields the message names) or, if this workload really needs "
        "more, loosen the namespace's pod-security.kubernetes.io/enforce level.",
    ),
    "sa": (
        "The pod template names a ServiceAccount that does not exist in the namespace, and the API refuses pods "
        "without it.",
        "their ServiceAccount does not exist",
        "Create the ServiceAccount or fix serviceAccountName in the pod template.",
    ),
    "priority": (
        "The pod template names a PriorityClass that does not exist.",
        "their PriorityClass does not exist",
        "Create the PriorityClass or fix priorityClassName in the pod template.",
    ),
    "policy": (
        "An admission policy (Kyverno, Gatekeeper or a custom webhook) denies the pods and says why.",
        "an admission policy denies them",
        "Make the pods satisfy the policy the message names, or fix the " "policy if it is wrong.",
    ),
    "psp": (
        "An older admission policy (PodSecurityPolicy, or OpenShift security context constraints) allows none of "
        "these pods.",
        "no pod security policy allows them",
        "Allow the ServiceAccount a suitable policy, or change " "the pod's securityContext to fit one.",
    ),
    "rbac": (
        "RBAC forbids the controller or user that creates the pods from doing what the message names.",
        "RBAC forbids it",
        "Grant the missing permission with a Role and RoleBinding, or remove what needs it.",
    ),
    "other": (
        "The API server forbids creating the pods; the message says what it objects to.",
        "the API forbids it",
        "Read the full message in the event and fix what it names.",
    ),
}


def _forbidden_kind(message: str) -> str:
    m = message.lower()
    if "failed calling webhook" in m or "exceeded quota" in m or "x509" in m:
        return ""  # a webhook that is down, quota and certificates are other findings
    if "violates podsecurity" in m:
        return "psa"
    if "error looking up service account" in m or ("serviceaccount" in m and "not found" in m and "forbidden" in m):
        return "sa"
    if "no priorityclass with name" in m:
        return "priority"
    if "admission webhook" in m and "denied the request" in m:
        return "policy"
    if "unable to validate against any" in m:
        return "psp"
    if "forbidden" in m:
        return (
            "rbac"
            if re.search(r"\bcannot (create|get|list|watch|update|patch|delete|set|use|impersonate)\b", m)
            else "other"
        )
    return ""


POOLS = {"ReplicaSet": "replicasets", "StatefulSet": "statefulsets", "DaemonSet": "daemonsets"}


def _owner(index: dict, kind: str, ns: str, obj: str) -> tuple[str, str, bool]:
    """(kind, name, still short of pods) of the workload an event is about; a ReplicaSet is traced to its Deployment.
    ``index`` maps (kind, namespace, name) to the object, built once."""
    o = index.get((kind, ns, obj))
    if o is None:
        return kind, obj, True
    st, sp = status(o), spec(o)
    short = (
        (st.get("currentNumberScheduled") or 0) < (st.get("desiredNumberScheduled") or 0)
        if kind == "DaemonSet"
        else (st.get("replicas") or 0) < (sp.get("replicas") if sp.get("replicas") is not None else 1)
    )
    if kind == "ReplicaSet":
        parent = next((r for r in meta(o).get("ownerReferences") or [] if r.get("kind") == "Deployment"), None)
        if parent:
            return "Deployment", parent.get("name") or obj, short
    return kind, obj, short


@check(AREA, needs=("events",), rank=25)
def pods_forbidden_at_creation(snap: Snapshot):
    """FailedCreate events whose cause is a refusal: Pod Security Admission, ServiceAccount, RBAC, policy, priority."""
    groups: dict[str, dict[tuple, str]] = {}
    index = {(k, namespace(o), name(o)): o for k, pool in POOLS.items() for o in snap.get(pool)}
    for e in snap.get("events"):
        if e.get("reason") != "FailedCreate":
            continue
        at = event_time(e)
        if not at or snap.now - at > 1800:
            continue
        message = e.get("message") or e.get("note") or ""
        kind = _forbidden_kind(message)
        about = e.get("involvedObject") or e.get("regarding") or {}
        if not kind or not about.get("name"):
            continue
        owner_kind, owner_name, short = _owner(
            index, about.get("kind") or "", about.get("namespace") or "", about["name"]
        )
        if not short:
            continue
        groups.setdefault(kind, {})[(owner_kind, about.get("namespace") or "", owner_name)] = message
    for kind, owners in groups.items():
        what, title_end, step = FORBIDDEN[kind]
        keys = list(owners)
        ok, ns, owner_name = keys[0]
        subject = f"{ok} {ns}/{owner_name}" if len(keys) == 1 else f"{len(keys)} workloads"
        evidence = []
        for (k, n, w), message in list(owners.items())[:5]:
            tail = (
                message.split("denied the request:", 1)[-1] if kind == "policy" else message.split("forbidden:", 1)[-1]
            )
            evidence.append(_cut(f"{k.lower()}/{n}/{w}: {tail.strip()}"))
        command = {
            "psa": f"kubectl get namespace {ns} --show-labels",
            "sa": f"kubectl -n {ns} get serviceaccounts",
            "priority": "kubectl get priorityclasses",
        }.get(kind, f"kubectl -n {ns} describe {ok.lower()} {owner_name}")
        yield Finding(
            "pods_forbidden_at_creation",
            AREA,
            "broken",
            f"{ok.lower()}/{ns}/{owner_name}",
            f"{subject} can't create pods: {title_end}",
            what,
            step,
            command,
            evidence,
            affects=len(keys) - 1,
            namespaces=sorted({k[1] for k in keys}),
            covers={f"{k[1]}/{k[0].lower()}/{k[2]}" for k in keys},
        )


# ── ServiceAccounts that do not exist ────────────────────────────────────────


def _template(kind: str, o: dict) -> dict:
    t = spec(o).get("jobTemplate", {}) if kind == "cronjob" else spec(o)
    return (((t.get("spec") or {}) if kind == "cronjob" else t).get("template") or {}).get("spec") or {}


def _lacks(kind: str, o: dict) -> bool:
    st, sp = status(o), spec(o)
    if kind == "daemonset":
        return (st.get("numberReady") or 0) < (st.get("desiredNumberScheduled") or 0)
    if kind == "cronjob":
        return False
    return (st.get("readyReplicas") or st.get("availableReplicas") or 0) < (
        sp.get("replicas") if sp.get("replicas") is not None else 1
    )


@check(AREA, needs=("serviceaccounts", "pods"), rank=20)
def service_account_missing(snap: Snapshot):
    """Pods and workloads that name a ServiceAccount that is not there."""
    have = {(namespace(a), name(a)) for a in snap.get("serviceaccounts")}
    if not have:
        return  # a cluster always has some: an empty list means they were not read
    leaving = {name(n) for n in snap.get("namespaces") if meta(n).get("deletionTimestamp")}
    refs: dict[tuple[str, str], dict] = {}

    def ref(ns: str, account: str) -> dict | None:
        if not account or ns in leaving or (ns, account) in have:
            return None
        return refs.setdefault((ns, account), {"pods": [], "workloads": [], "owners": [], "short": False})

    for p in snap.get("pods"):
        age = _age(snap, p)
        if (age is not None and age < NEW) or status(p).get("phase") in ("Succeeded", "Failed"):
            continue
        r = ref(namespace(p), spec(p).get("serviceAccountName") or spec(p).get("serviceAccount") or "")
        if r:
            r["pods"].append(name(p))
    for key, kind in (
        ("deployments", "deployment"),
        ("statefulsets", "statefulset"),
        ("daemonsets", "daemonset"),
        ("cronjobs", "cronjob"),
    ):
        for w in snap.get(key):
            age = _age(snap, w)
            if (
                (age is not None and age < NEW)
                or (kind in ("deployment", "statefulset") and spec(w).get("replicas") == 0)
                or (kind == "cronjob" and spec(w).get("suspend"))
            ):
                continue
            r = ref(namespace(w), _template(kind, w).get("serviceAccountName") or "")
            if r:
                short = _lacks(kind, w)
                r["workloads"].append(f"{kind}/{namespace(w)}/{name(w)}" + (" has too few pods" if short else ""))
                r["owners"].append(f"{namespace(w)}/{kind}/{name(w)}")
                r["short"] = r["short"] or short
    for (ns, account), r in refs.items():
        evidence = [w for w in r["workloads"][:3]]
        if r["pods"]:
            evidence.append(f"{_plural(len(r['pods']), 'pod')} still running with it: {', '.join(r['pods'][:3])}")
        if r["short"]:
            cause = (
                "The API refuses to create pods with a ServiceAccount that does not exist, so these workloads "
                "cannot replace or add pods."
            )
        else:
            cause = (
                "Its pods keep running, but their tokens stop being valid and they cannot call the API; a "
                "restart, rollout or reschedule will fail to create new pods."
            )
        yield Finding(
            "service_account_missing",
            AREA,
            "broken" if r["short"] else "at_risk",
            f"serviceaccount/{ns}/{account}",
            f"ServiceAccount {ns}/{account} does not exist but is still in use",
            cause,
            f"Recreate ServiceAccount {account} in {ns} (with the same RBAC bindings), or point the workloads "
            "at one that exists.",
            f"kubectl -n {ns} get serviceaccounts",
            evidence,
            affects=len(r["pods"]) + len(r["workloads"]),
            namespaces=[ns],
            covers={f"{ns}/pod/{p}" for p in r["pods"]} | set(r["owners"]),
        )


# ── certificate signing requests ─────────────────────────────────────────────

SERVING = "kubernetes.io/kubelet-serving"
CLIENT_KUBELET = "kubernetes.io/kube-apiserver-client-kubelet"


@check(AREA, needs=("certificatesigningrequests",))
def csr_pending(snap: Snapshot):
    """Certificate requests nobody approved: kubelet ones break nodes, others are only worth a mention after a day.
    A request is not pending when the same user later got a certificate for the same signer: kubelets retry, and the
    stale ones stay around. Nodes are counted, not requests."""
    csrs = snap.get("certificatesigningrequests")
    issued: dict[tuple[str, str], float] = {}
    for c in csrs:
        st = status(c)
        if st.get("certificate") or any(
            x.get("type") == "Approved" and x.get("status") != "False" for x in st.get("conditions") or []
        ):
            born = ts(meta(c).get("creationTimestamp"))
            key = (spec(c).get("signerName") or "", spec(c).get("username") or "")
            if born is not None and born > issued.get(key, 0.0):
                issued[key] = born
    groups: dict[str, dict[str, list[tuple[dict, float]]]] = {}  # kind -> user -> its pending requests
    for c in csrs:
        st = status(c)
        if st.get("certificate") or any(
            x.get("type") in ("Approved", "Denied", "Failed") and x.get("status") != "False"
            for x in st.get("conditions") or []
        ):
            continue
        age = _age(snap, c)
        signer, user = spec(c).get("signerName") or "", spec(c).get("username") or ""
        if age is None or issued.get((signer, user), 0.0) > snap.now - age:
            continue
        if signer == SERVING and age >= 900:
            kind = "serving"
        elif signer == CLIENT_KUBELET and age >= 900:
            kind = "renew" if user.startswith("system:node:") else "join"
        elif signer not in (SERVING, CLIENT_KUBELET) and age >= DAY:
            kind = "other"
        else:
            continue
        groups.setdefault(kind, {}).setdefault(user or name(c), []).append((c, age))

    def lines(by_user):
        out = []
        for user, reqs in list(by_user.items())[:5]:
            out.append(f"{user}: {', '.join(name(c) for c, _ in reqs[:2])}, pending {_span(max(a for _, a in reqs))}")
        return out

    def first(by_user):
        return name(next(iter(by_user.values()))[0][0])

    command = "kubectl get csr"
    if by_user := groups.get("serving"):
        nodes = [u.removeprefix("system:node:") for u in by_user]
        yield Finding(
            "csr_pending",
            AREA,
            "broken",
            f"csr/{first(by_user)}",
            f"{_plural(len(nodes), 'node')} wait for a kubelet serving certificate ({', '.join(nodes[:3])}"
            f"{' and more' if len(nodes) > 3 else ''})",
            "Serving certificates of kubelets are not approved automatically. Until they are, `kubectl logs`, `exec`, "
            "port-forward and metrics scraping of pods on those nodes fail with x509 or 'tls: internal error'.",
            "Check they come from your nodes and approve them with `kubectl certificate approve <name>`; install an "
            "approver you trust so new nodes do not wait.",
            command,
            lines(by_user),
            affects=len(nodes),
        )
    if by_user := groups.get("join"):
        n = sum(len(v) for v in by_user.values())
        yield Finding(
            "csr_pending",
            AREA,
            "broken",
            f"csr/{first(by_user)}",
            f"{_plural(n, 'node bootstrap certificate request')} pending: the node{'s' if n > 1 else ''} cannot join",
            "A new kubelet asks for its first client certificate and nothing approves it, so it cannot join the "
            "cluster. Normally the controller manager approves bootstrap requests; likely its RBAC or approver is "
            "missing.",
            "Check the bootstrap token and the system:certificates.k8s.io:certificatesigningrequests:nodeclient "
            "ClusterRoleBinding; approve by hand if the request is yours.",
            command,
            lines(by_user),
            affects=n,
        )
    if by_user := groups.get("renew"):
        nodes = [u.removeprefix("system:node:") for u in by_user]
        yield Finding(
            "csr_pending",
            AREA,
            "at_risk",
            f"csr/{first(by_user)}",
            f"{_plural(len(nodes), 'node')} cannot renew the kubelet client certificate ({', '.join(nodes[:3])}"
            f"{' and more' if len(nodes) > 3 else ''}): they go NotReady when the old one expires",
            "The kubelets ask for a new client certificate before the old one runs out and nothing approves it. The "
            "node keeps working until the old one expires, then it cannot talk to the API server.",
            "Find why renewals are not auto-approved (the nodeclient and selfnodeclient ClusterRoleBindings) and "
            "approve the pending ones.",
            command,
            lines(by_user),
            affects=len(nodes),
        )
    if by_user := groups.get("other"):
        n = sum(len(v) for v in by_user.values())
        yield Finding(
            "csr_pending",
            AREA,
            "notice",
            f"csr/{first(by_user)}",
            f"{_plural(n, 'certificate request')} waiting for approval for over a day",
            "Requests nobody approved or denied; they are deleted after 24 hours and whoever asked has to ask again.",
            "Approve or deny them so they do not pile up.",
            command,
            lines(by_user),
            affects=n,
        )


# ── cert-manager ─────────────────────────────────────────────────────────────


def _issuer(c: dict) -> str:
    ref = spec(c).get("issuerRef") or {}
    return f"{ref.get('kind') or 'Issuer'} {ref.get('name') or '?'}"


@check(AREA, needs=("certificates",))
def certificate_not_ready(snap: Snapshot):
    """cert-manager Certificates that are not Ready after 15 minutes, grouped by the issuer that fails them."""
    groups: dict[str, list[dict]] = {}
    for c in snap.get("certificates"):
        age = _age(snap, c)
        if age is None or age < 900 or not name(c):
            continue
        ready = condition(c, "Ready")
        if ready.get("status") == "False":
            # an old Certificate that started re-issuing seconds ago is not stuck: count from the Ready transition
            since = ts(ready.get("lastTransitionTime"))
            if since is not None and snap.now - since < 900:
                continue
            groups.setdefault(_issuer(c), []).append(c)
        elif not status(c).get("conditions"):
            groups.setdefault("", []).append(c)
    for issuer, items in groups.items():
        first = items[0]
        evidence = []
        for c in items[:5]:
            say = condition(c, "Issuing").get("message") or condition(c, "Ready").get("message") or "no message"
            since = ts(condition(c, "Ready").get("lastTransitionTime"))
            how_long = f" (not Ready for {_span(snap.now - since)})" if since is not None else ""
            evidence.append(_cut(f"{namespace(c)}/{name(c)}{how_long}: {say}"))
        cmd = f"kubectl -n {namespace(first)} describe certificate {name(first)}"
        if issuer:
            yield Finding(
                "certificate_not_ready",
                AREA,
                "broken",
                _ref("certificate", first),
                f"{_plural(len(items), 'certificate')} can't be issued by {issuer}",
                "cert-manager keeps failing to issue them, so their TLS secrets are missing or stale. The last error "
                "is "
                "in the evidence: likely the issuer is not Ready, an ACME challenge fails, or the CA rate limits.",
                "Read the Certificate's events and its CertificateRequest, Order and Challenge, and fix what they "
                "name.",
                cmd,
                evidence,
                affects=len(items) - 1,
                namespaces=sorted({namespace(c) for c in items}),
            )
        else:
            yield Finding(
                "certificate_not_ready",
                AREA,
                "broken",
                _ref("certificate", first),
                f"{_plural(len(items), 'Certificate')} with no status: cert-manager is not processing them",
                "cert-manager has not touched them since they were created, so it is likely not running or its webhook "
                "or CRDs are broken.",
                "Check the cert-manager pods and their logs.",
                cmd,
                [f"{namespace(c)}/{name(c)}: no status after {_span(_age(snap, c) or 0)}" for c in items[:5]],
                affects=len(items) - 1,
                namespaces=sorted({namespace(c) for c in items}),
            )


@check(AREA, needs=("certificates",))
def certificate_renewal_overdue(snap: Snapshot):
    """Certificates that should have been renewed already, or have expired while cert-manager says Ready."""
    expired, late = [], []
    for c in snap.get("certificates"):
        st = status(c)
        end, renew = ts(st.get("notAfter")), ts(st.get("renewalTime"))
        if end is None or condition(c, "Ready").get("status") == "False":
            continue
        if end < snap.now:
            expired.append((c, end))
        elif renew is not None and snap.now - renew > 3600:
            late.append((c, end, renew))
    if expired:
        c = expired[0][0]
        yield Finding(
            "certificate_renewal_overdue",
            AREA,
            "broken",
            _ref("certificate", c),
            f"{_plural(len(expired), 'certificate')} have expired and were not renewed",
            "cert-manager did not renew them in time, so whatever serves them now presents an expired certificate and "
            "clients get x509 errors.",
            "Find why renewal failed (events on the Certificate, the issuer, cert-manager " "logs) and re-issue.",
            f"kubectl -n {namespace(c)} describe certificate {name(c)}",
            [f"{namespace(x)}/{name(x)}: expired {_span(snap.now - e)} ago" for x, e in expired[:5]],
            affects=len(expired) - 1,
            namespaces=sorted({namespace(x) for x, _ in expired}),
        )
    if late:
        c = late[0][0]
        yield Finding(
            "certificate_renewal_overdue",
            AREA,
            "at_risk",
            _ref("certificate", c),
            f"cert-manager has not renewed {_plural(len(late), 'certificate')}: the renewal time passed",
            "Renewal normally starts within minutes of the renewal time. That it has not means it is failing or "
            "stuck, and "
            "the certificate expires at the end date if nothing changes.",
            "Read the Certificate's events and cert-manager's logs for why it did not renew.",
            f"kubectl -n {namespace(c)} describe certificate {name(c)}",
            [
                f"{namespace(x)}/{name(x)}: renewal was due {_span(snap.now - r)} ago, expires in {_span(e - snap.now)}"
                for x, e, r in late[:5]
            ],
            affects=len(late) - 1,
            namespaces=sorted({namespace(x) for x, _, _ in late}),
        )


# ── caBundle certificates ────────────────────────────────────────────────────

_PEM = re.compile(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", re.DOTALL)


def _tlv(der: bytes, pos: int) -> tuple[int, int, int]:
    """(tag, content start, content end) of the DER element at pos."""
    if pos + 2 > len(der):
        raise ValueError("short")
    tag, length, pos = der[pos], der[pos + 1], pos + 2
    if length & 0x80:
        k = length & 0x7F
        if k == 0 or k > 4 or pos + k > len(der):
            raise ValueError("bad length")
        length, pos = int.from_bytes(der[pos : pos + k], "big"), pos + k
    if pos + length > len(der):
        raise ValueError("short")
    return tag, pos, pos + length


def _der_time(tag: int, raw: bytes) -> float:
    text = raw.decode("ascii")
    if tag == 0x17 and len(text) == 13:  # UTCTime YYMMDDHHMMSSZ: 50-99 is 19xx, 00-49 is 20xx
        year = int(text[:2])
        text = f"{1900 + year if year >= 50 else 2000 + year}{text[2:]}"
    elif tag != 0x18 or len(text) != 15:
        raise ValueError("not a time")
    if not text.endswith("Z"):
        raise ValueError("not UTC")
    return datetime.strptime(text, "%Y%m%d%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


def _validity(der: bytes) -> tuple[float, float]:
    """(notBefore, notAfter) of one DER X.509 certificate: Certificate > tbsCertificate > validity."""
    tag, start, _ = _tlv(der, 0)
    if tag != 0x30:
        raise ValueError("not a certificate")
    tag, pos, _ = _tlv(der, start)  # tbsCertificate
    if tag != 0x30:
        raise ValueError("not a certificate")
    tag, _, end = _tlv(der, pos)
    if tag == 0xA0:  # the optional [0] version
        pos = end
    for _ in range(3):  # serial number, signature algorithm, issuer
        pos = _tlv(der, pos)[2]
    tag, pos, _ = _tlv(der, pos)  # validity
    if tag != 0x30:
        raise ValueError("no validity")
    times = []
    for _ in range(2):
        t, a, b = _tlv(der, pos)
        times.append(_der_time(t, der[a:b]))
        pos = b
    return times[0], times[1]


def ca_bundle_validity(bundle) -> list[tuple[float, float]]:
    """(notBefore, notAfter) of every certificate in a caBundle (base64 of PEM), read with the standard library only.
    Whatever cannot be read is left out, never guessed: an empty list means unknown."""
    try:
        pem = base64.b64decode(bundle, validate=True).decode("ascii")
    except (binascii.Error, TypeError, ValueError):
        return []
    out = []
    for body in _PEM.findall(pem):
        try:
            out.append(_validity(base64.b64decode("".join(body.split()), validate=True)))
        except (binascii.Error, ValueError, IndexError, OverflowError):
            continue
    return out


def _bundles(snap: Snapshot):
    """(ref, caBundle) of every webhook configuration and APIService that carries one."""
    for key, kind in (
        ("validatingwebhookconfigurations", "validatingwebhookconfiguration"),
        ("mutatingwebhookconfigurations", "mutatingwebhookconfiguration"),
    ):
        for cfg in snap.get(key):
            seen = set()
            for h in cfg.get("webhooks") or []:
                b = (h.get("clientConfig") or {}).get("caBundle")
                if b and b not in seen:
                    seen.add(b)
                    yield f"{kind}/{name(cfg)}", b
    for a in snap.get("apiservices"):
        if spec(a).get("caBundle") and not spec(a).get("insecureSkipTLSVerify"):
            yield f"apiservice/{name(a)}", spec(a)["caBundle"]


@check(AREA, needs=("validatingwebhookconfigurations", "mutatingwebhookconfigurations", "apiservices"))
def ca_bundle_expiring(snap: Snapshot):
    """Webhooks and aggregated APIs whose CA has expired or will soon. A bundle that still holds one good CA is a
    rotation in progress and is fine. "Soon" scales with the certificate's life: the smaller of 14 days and a twentieth
    of it, so a certificate that is renewed by design before then is never reported. Knative makes 7-day certificates
    and renews on the first resync (every 10 hours) inside the last 24 hours, so it can still hold one for 14 hours:
    a tenth (16.8 hours) would flag healthy ones. The
    wider one-month notice is for long-lived CAs only, from 150 days."""
    states: dict[str, list[tuple[str, float]]] = {"expired": [], "soon": [], "later": []}
    for ref, bundle in _bundles(snap):
        valid = ca_bundle_validity(bundle)
        if not valid:
            continue
        born, end = max(valid, key=lambda v: v[1])
        left = end - snap.now
        life = end - born
        state = (
            "expired"
            if left < 0
            else (
                "soon"
                if left <= min(14 * DAY, life / 20)
                else "later" if life >= 150 * DAY and left <= 30 * DAY else ""
            )
        )
        if state and (ref, end) not in states[state]:
            states[state].append((ref, end))
    for state, severity in (("expired", "broken"), ("soon", "at_risk"), ("later", "notice")):
        items = sorted(states[state], key=lambda it: it[1])
        if not items:
            continue
        when = {"expired": "has expired", "soon": "is about to expire", "later": "expires within a month"}[state]
        day = lambda end: datetime.fromtimestamp(end, timezone.utc).strftime("%Y-%m-%d")  # noqa: E731
        evidence = [
            f"{ref}: CA {'expired' if end < snap.now else 'expires'} {day(end)} "
            f"({_span(abs(end - snap.now))} {'ago' if end < snap.now else 'left'})"
            for ref, end in items[:5]
        ]
        yield Finding(
            "ca_bundle_expiring",
            AREA,
            severity,
            items[0][0],
            f"The CA certificate of {len(items)} webhook{'s' if len(items) != 1 else ''} or APIService"
            f"{'s' if len(items) != 1 else ''} {when}",
            "The API server verifies the server behind a webhook or aggregated API against this CA; once it has "
            "expired every call fails TLS verification (x509). With failurePolicy Fail that blocks writes, and an "
            "APIService goes Unavailable. Only the CA in the configuration is visible here, not the certificate the "
            "server presents.",
            "Issue a new CA and make the server present a certificate signed by it; if cert-manager's cainjector fills "
            "the caBundle, check that it is running and that the Certificate is Ready.",
            f"kubectl get {items[0][0]} -o yaml",
            evidence,
            affects=len(items) - 1,
        )


# ── x509 errors ──────────────────────────────────────────────────────────────

X509 = {  # kind -> (title end, cause, next step)
    "expired": (
        "an expired certificate (x509)",
        "A certificate on the path of these requests has expired; the message names the webhook or host. "
        "Everything that calls it fails TLS verification until it is renewed.",
        "Renew the certificate on the server the message names (or fix the cert-manager Certificate that makes it).",
    ),
    "notyet": (
        "a certificate that is not yet valid (x509)",
        "The certificate's start date is in the future for the machine that checks it, which usually means a wrong "
        "clock (NTP down, or a clock that jumped) on that node or the control plane.",
        "Compare the clocks of the nodes and the control plane and fix time synchronisation.",
    ),
    "unknown": (
        "a certificate signed by an unknown authority (x509)",
        "The caller does not trust the CA that signed the server's certificate: likely a rotated CA, a stale "
        "caBundle, or a private registry or proxy CA that is not installed on the nodes.",
        "Find the host in the message and give the caller its CA (caBundle, or the node's trust store).",
    ),
    "name": (
        "a certificate for the wrong name (x509)",
        "The certificate does not list the name or IP that is being called (the name in the message is not in "
        "its SANs).",
        "Reissue the certificate with the name or IP the caller uses, or call it by a name it has.",
    ),
    "other": (
        "a certificate error (x509)",
        "TLS verification fails; the message says why.",
        "Read the message and fix the certificate it names.",
    ),
}


def _x509_kind(text: str) -> str:
    t = text.lower()
    if "x509" not in t:
        return ""
    if "unknown authority" in t:
        return "unknown"
    if "expired or is not yet valid" in t or "has expired" in t:
        return "notyet" if re.search(r"\bis before\b", t) else "expired"
    if "is valid for" in t or "any ip sans" in t or "cannot validate certificate for" in t:
        return "name"
    return "other"


@check(AREA, needs=("events",))
def x509_errors(snap: Snapshot):
    """x509 errors in recent events or in the API server's own health output, grouped by what they mean. Broken only
    when it is happening now: seen in the last 10 minutes and more than twice, or in the health output. A single
    event, or one that has gone quiet, is at risk."""
    groups: dict[str, list[tuple[str, str, bool, str, str]]] = {}  # kind -> (ref, message, now, namespace, pod)
    for e in snap.get("events"):
        at = event_time(e)
        message = e.get("message") or e.get("note") or ""
        kind = _x509_kind(message)
        if not kind or not at or snap.now - at > 1800:
            continue
        about = e.get("involvedObject") or e.get("regarding") or {}
        ref = "/".join(
            x for x in ((about.get("kind") or "").lower(), about.get("namespace") or "", about.get("name") or "") if x
        )
        hot = snap.now - at <= 600 and (e.get("count") or (e.get("series") or {}).get("count") or 1) > 2
        pod = about.get("name") or "" if about.get("kind") == "Pod" else ""
        if not any(x[0] == ref and x[1] == message for x in groups.setdefault(kind, [])):
            groups[kind].append((ref, message, hot, about.get("namespace") or "", pod))
    for key, value in snap.health.items():
        if kind := _x509_kind(str(value)):
            groups.setdefault(kind, []).append((f"apiserver/readyz/{key}", str(value), True, "", ""))
    for kind, items in groups.items():
        end, cause, step = X509[kind]
        refs = list(dict.fromkeys(r for r, *_ in items))
        spaces = {ns for *_, ns, _ in items}
        yield Finding(
            "x509_errors",
            AREA,
            "broken" if any(hot for _, _, hot, _, _ in items) else "at_risk",
            refs[0] or "cluster",
            f"{_plural(len(refs), 'object')} {'fails' if len(refs) == 1 else 'fail'} TLS with {end}",
            cause,
            step,
            "kubectl get events -A --field-selector type=Warning",
            [_cut(f"{r}: {m}") for r, m, *_ in items[:5]],
            affects=len(refs) - 1,
            namespaces=[] if "" in spaces else sorted(spaces),
            covers={f"{ns}/pod/{pod}" for *_, ns, pod in items if pod},
        )
