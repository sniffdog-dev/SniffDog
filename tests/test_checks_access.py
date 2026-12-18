"""Access checks: image pulls, forbidden pod creation, ServiceAccounts, CSRs, cert-manager, CA bundles, x509."""

import base64
from datetime import datetime, timezone

from backend.harness.casualties import ts
from backend.harness.checks import access, base
from backend.harness.checks.base import Snapshot

NOW = ts("2026-12-18T12:00:00Z")
DAY = 86400

# Real self-signed certificates made with openssl (no private keys): valid 2025-01-01 to 2027-01-01 (UTCTime), valid
# 2020-01-01 to 2020-02-01 (expired), and valid until 2055-12-31 (GeneralizedTime).
PEM_2027 = """-----BEGIN CERTIFICATE-----
MIIBijCCAS+gAwIBAgIUMeV4b+gSj8bK7pOmowtnAig9MN0wCgYIKoZIzj0EAwIw
GjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1hMB4XDTI1MDEwMTAwMDAwMFoXDTI3
MDEwMTAwMDAwMFowGjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1hMFkwEwYHKoZI
zj0CAQYIKoZIzj0DAQcDQgAEuOIK65ork2HsXVpeBbWvjWv28/4VaRRBvVM04g6m
PO2Uc4LdzvQ8ulE0ZHvPiggtOaByjWgj5gTWuDwjvpSpL6NTMFEwHQYDVR0OBBYE
FFK9zCUFW7u+7+0+UIE93bLYrpNqMB8GA1UdIwQYMBaAFFK9zCUFW7u+7+0+UIE9
3bLYrpNqMA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSQAwRgIhAOVwMeQs
UD4Cbfao5yqPzS4NFAqyPXGDC5z9daKMHC7rAiEAiXp8ZPae1bYwgfncsLGW/lal
8suzbE2u+zD0HSoyLvU=
-----END CERTIFICATE-----
"""
PEM_EXPIRED = """-----BEGIN CERTIFICATE-----
MIIBiTCCAS+gAwIBAgIUXOWfhxOH9YrEhE44Rhe2k0Q0dNYwCgYIKoZIzj0EAwIw
GjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1iMB4XDTIwMDEwMTAwMDAwMFoXDTIw
MDIwMTAwMDAwMFowGjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1iMFkwEwYHKoZI
zj0CAQYIKoZIzj0DAQcDQgAEXSHVntD8k/gI2poAIkL45i2tPxzBv2HhKgLZQG+1
r01/6ssnUrQcPA2GlsyZYJXhrTnN/0EmLhF6jP2fFXXFqKNTMFEwHQYDVR0OBBYE
FN6k5JVdxVBLmJV6oHDBy+SrZ4w2MB8GA1UdIwQYMBaAFN6k5JVdxVBLmJV6oHDB
y+SrZ4w2MA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAKsErTEi
VXnA/HN5bqywyGLQj+5zxJATBi8WcisLDSoMAiAUkM5E3UARZnnVhca7RZlS0YzD
8YUkeu8Alc0fScAquA==
-----END CERTIFICATE-----
"""
PEM_2055 = """-----BEGIN CERTIFICATE-----
MIIBjDCCATGgAwIBAgIUCbbYtov6xuRrEHmS1Hz9ESwnfcEwCgYIKoZIzj0EAwIw
GjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1jMCAXDTI1MDEwMTAwMDAwMFoYDzIw
NTUxMjMxMjM1OTU5WjAaMRgwFgYDVQQDDA9zbmlmZmRvZy10ZXN0LWMwWTATBgcq
hkjOPQIBBggqhkjOPQMBBwNCAAR3bt/8hgcxb8HHUq2UtFRCHWrwttrvqYCKyQwr
NPBxJxtN2ByPADKchNNL2LCclJWC3Po1q493K5tgX8IOe8Gwo1MwUTAdBgNVHQ4E
FgQUgUe2epVnxxybkRVXnUEsKlBqkQcwHwYDVR0jBBgwFoAUgUe2epVnxxybkRVX
nUEsKlBqkQcwDwYDVR0TAQH/BAUwAwEB/zAKBggqhkjOPQQDAgNJADBGAiEAyXDi
GqpMdNS1bVRcf2MlIpW4Q9LKVA0m55QugGxFTkkCIQCzZJGO+IfTgu+2L6VLfp+G
MhXq5dbQzoYuUNwf0pcdLw==
-----END CERTIFICATE-----
"""

PEM_WEEK = """-----BEGIN CERTIFICATE-----
MIIBiTCCAS+gAwIBAgIUT/1EG5WGe1RpsZ0gaclMRNzQ64EwCgYIKoZIzj0EAwIw
GjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1kMB4XDTI2MTIxODAwMDAwMFoXDTI2
MTIyNTAwMDAwMFowGjEYMBYGA1UEAwwPc25pZmZkb2ctdGVzdC1kMFkwEwYHKoZI
zj0CAQYIKoZIzj0DAQcDQgAE4PZ2wR57wjSzBmDaD2p29eHjw4FSqH5JaqZFnP0k
/FeuD0AGApdjc66J1xxWFpZd1ZDtGn+4U7BmeWEfzB+on6NTMFEwHQYDVR0OBBYE
FPz2DwiSpX2RxHtjMqszxhe7bLX1MB8GA1UdIwQYMBaAFPz2DwiSpX2RxHtjMqsz
xhe7bLX1MA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAKBo6NnC
Nur5ymuJ3R8/5axef7kymMucDVcum+CNIfLUAiAVYLSw3Xd3kd316IJ7LV4AXI1a
938saUK2reL12agWPg==
-----END CERTIFICATE-----
"""  # valid 2026-12-18 to 2026-12-25: seven days, like Knative's webhook certificates


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(now=NOW, **objects):
    health = objects.pop("health", {})
    return Snapshot(objects=objects, health=health, now=now)


def found(fn, s):
    return list(fn(s))


def b64(pem: str) -> str:
    return base64.b64encode(pem.encode()).decode()


def text_of(f) -> str:
    return " ".join([f.title, f.cause, f.next_step, f.command, *f.evidence])


# ── reading a CA bundle ──────────────────────────────────────────────────────


def test_ca_bundle_validity_is_read_from_real_certificates():
    assert access.ca_bundle_validity(b64(PEM_2027)) == [(ts("2025-01-01T00:00:00Z"), ts("2027-01-01T00:00:00Z"))]
    assert access.ca_bundle_validity(b64(PEM_EXPIRED)) == [(ts("2020-01-01T00:00:00Z"), ts("2020-02-01T00:00:00Z"))]
    assert access.ca_bundle_validity(b64(PEM_2055))[0][1] == ts("2055-12-31T23:59:59Z")  # GeneralizedTime
    assert len(access.ca_bundle_validity(b64(PEM_EXPIRED + PEM_2027))) == 2


def test_ca_bundle_that_cannot_be_read_gives_nothing():
    for bad in (
        None,
        "",
        "not base64 !!",
        b64("hello"),
        b64("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"),
        b64(PEM_2027)[:-40],
        b64("-----BEGIN CERTIFICATE-----\n\n-----END CERTIFICATE-----"),
        42,
    ):
        assert access.ca_bundle_validity(bad) == []


# ── images that cannot be pulled ─────────────────────────────────────────────

REGISTRY_401 = (
    'rpc error: code = Unknown desc = failed to pull and unpack image "registry.example.com/team/app:1.2": '
    'failed to resolve reference "registry.example.com/team/app:1.2": failed to authorize: failed to fetch '
    "anonymous token: unexpected status from GET request to https://registry.example.com/token?scope=x: "
    "401 Unauthorized"
)


def pull_pod(ns, pod_name, image, message, *, reason="ImagePullBackOff", secrets=None, age=3600, owner="Deployment"):
    return {
        "metadata": {
            "namespace": ns,
            "name": pod_name,
            "creationTimestamp": iso(age),
            "ownerReferences": [{"kind": "ReplicaSet", "name": pod_name.rsplit("-", 1)[0]}],
        },
        "spec": {
            "containers": [{"name": "app", "image": image}],
            **({"imagePullSecrets": [{"name": s} for s in secrets]} if secrets else {}),
        },
        "status": {
            "phase": "Pending",
            "containerStatuses": [
                {
                    "name": "app",
                    "image": image,
                    "ready": False,
                    "state": {"waiting": {"reason": reason, "message": message}},
                }
            ],
        },
    }


def pull_event(ns, pod_name, message, reason="Failed", ago=120):
    return {
        "metadata": {"namespace": ns, "name": f"{pod_name}.{reason}"},
        "type": "Warning",
        "reason": reason,
        "involvedObject": {"kind": "Pod", "name": pod_name, "namespace": ns},
        "message": message,
        "count": 4,
        "lastTimestamp": iso(ago),
    }


def test_pull_with_refused_credentials_is_told_apart_and_grouped_by_registry():
    img = "registry.example.com/team/app:1.2"
    s = snap(
        pods=[
            pull_pod("prod", "app-7d-aaa", img, REGISTRY_401, reason="ErrImagePull"),
            pull_pod("prod", "app-7d-bbb", img, 'Back-off pulling image "' + img + '"'),
            pull_pod("web", "site-1-ccc", "nginx:1.27", "Back-off pulling image"),
        ],
        events=[pull_event("prod", "app-7d-bbb", f'Failed to pull image "{img}": {REGISTRY_401}')],
    )
    [f] = found(access.image_pull_denied, s)
    assert f.check == "image_pull_denied" and f.severity == "broken" and f.area == "access"
    assert "registry.example.com" in f.title and "2 pods" in f.title and f.ref == "registry/registry.example.com"
    assert "no imagePullSecrets" in text_of(f) and "prod/app-7d-aaa" in " ".join(f.evidence)
    assert found(access.image_pull_rate_limited, s) == []


def test_a_pull_secret_the_kubelet_could_not_find_is_named():
    img = "registry.example.com/team/app:1.2"
    s = snap(
        pods=[pull_pod("prod", "app-7d-aaa", img, REGISTRY_401, reason="ErrImagePull", secrets=["regcred"])],
        events=[
            pull_event(
                "prod",
                "app-7d-aaa",
                "Unable to retrieve some image pull secrets (regcred); "
                "attempting to pull the image may not succeed.",
                reason="FailedToRetrieveImagePullSecret",
            )
        ],
    )
    [f] = found(access.image_pull_denied, s)
    assert "regcred" in text_of(f) and "does not exist" in f.cause


def test_a_pull_secret_that_exists_but_is_refused_points_at_its_login():
    img = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/api:3"
    msg = (
        f'failed to pull and unpack image "{img}": failed to resolve reference "{img}": pulling from host '
        "123456789012.dkr.ecr.eu-west-1.amazonaws.com failed with status code [manifests 3]: 403 Forbidden"
    )
    [f] = found(
        access.image_pull_denied,
        snap(pods=[pull_pod("prod", "api-1-x", img, msg, reason="ErrImagePull", secrets=["ecr-login"])]),
    )
    assert "ecr-login" in text_of(f) and "12 hours" in text_of(f)


def test_the_registry_that_cannot_tell_private_from_missing_is_said_so():
    msg = (
        'rpc error: code = Unknown desc = failed to pull and unpack image "docker.io/acme/api:5": failed to '
        "resolve reference: pull access denied, repository does not exist or may require authorization: server "
        "message: insufficient_scope: authorization failed"
    )
    [f] = found(
        access.image_pull_denied, snap(pods=[pull_pod("prod", "api-1-x", "acme/api:5", msg, reason="ErrImagePull")])
    )
    assert f.ref == "registry/docker.io" and "name" in f.cause and "credentials" in f.cause


def test_wrong_image_name_or_tag_is_not_a_credentials_problem():
    msg = 'rpc error: code = NotFound desc = failed to pull and unpack image "acme/api:9.9": manifest unknown'
    s = snap(
        pods=[
            pull_pod("prod", "api-1-x", "acme/api:9.9", msg, reason="ErrImagePull"),
            pull_pod("prod", "api-2-x", "acme/api:9.9", "Back-off pulling image"),
        ],
        events=[
            pull_event("prod", "api-2-x", 'Failed to pull image "acme/api:9.9": manifest for acme/api:9.9 not found')
        ],
    )
    assert found(access.image_pull_denied, s) == [] and found(access.image_pull_rate_limited, s) == []


def test_pull_rate_limit_is_its_own_finding():
    msg = (
        'failed to pull and unpack image "docker.io/library/nginx:1.27": failed to copy: httpReadSeeker: failed open: '
        "unexpected status code https://registry-1.docker.io/v2/library/nginx/manifests/sha256:ab: 429 Too Many "
        "Requests - Server message: toomanyrequests: You have reached your unauthenticated pull rate limit"
    )
    s = snap(
        pods=[
            pull_pod("a", "n-1-x", "nginx:1.27", msg, reason="ErrImagePull"),
            pull_pod("b", "n-2-x", "nginx:1.27", msg, reason="ErrImagePull"),
        ]
    )
    [f] = found(access.image_pull_rate_limited, s)
    assert f.check == "image_pull_rate_limited" and f.severity == "broken" and "docker.io" in f.title
    assert "2 pods" in f.title and "authenticat" in f.next_step and found(access.image_pull_denied, s) == []


def test_pulls_that_are_new_running_or_unexplained_are_silent():
    img = "registry.example.com/team/app:1.2"
    running = pull_pod("prod", "ok-1-x", img, "")
    running["status"]["containerStatuses"][0]["state"] = {"running": {}}
    s = snap(
        pods=[
            pull_pod("prod", "new-1-x", img, REGISTRY_401, reason="ErrImagePull", age=90),
            running,
            pull_pod("prod", "mystery-1-x", img, 'Back-off pulling image "x"'),
            {},
            {"status": None},
            {"metadata": {"name": "p"}, "status": {"containerStatuses": [{"state": None}]}},
        ]
    )
    assert found(access.image_pull_denied, s) == [] and found(access.image_pull_rate_limited, snap()) == []


# ── pods that cannot be created ──────────────────────────────────────────────

PSA = (
    'Error creating: pods "web-7d9f8c-" is forbidden: violates PodSecurity "restricted:latest": '
    'allowPrivilegeEscalation != false (container "web" must set securityContext.allowPrivilegeEscalation=false), '
    'unrestricted capabilities (container "web" must set securityContext.capabilities.drop=["ALL"])'
)
NO_SA = (
    'Error creating: pods "web-7d9f8c-" is forbidden: error looking up service account prod/web-sa: '
    'serviceaccount "web-sa" not found'
)


def rs(ns, rs_name, deployment, want=3, have=0):
    return {
        "metadata": {"namespace": ns, "name": rs_name, "ownerReferences": [{"kind": "Deployment", "name": deployment}]},
        "spec": {"replicas": want},
        "status": {"replicas": have},
    }


def failed_create(ns, rs_name, message, ago=300):
    return {
        "metadata": {"namespace": ns, "name": f"{rs_name}.fc"},
        "type": "Warning",
        "reason": "FailedCreate",
        "involvedObject": {"kind": "ReplicaSet", "name": rs_name, "namespace": ns},
        "message": message,
        "count": 12,
        "lastTimestamp": iso(ago),
    }


def test_pod_security_admission_blocks_a_deployment():
    s = snap(events=[failed_create("prod", "web-7d9f8c", PSA)], replicasets=[rs("prod", "web-7d9f8c", "web")])
    [f] = found(access.pods_forbidden_at_creation, s)
    assert f.severity == "broken" and f.ref == "deployment/prod/web" and "Pod Security" in f.title
    assert "allowPrivilegeEscalation" in " ".join(f.evidence) and "pod-security.kubernetes.io" in f.next_step
    assert f.command == "kubectl get namespace prod --show-labels"


def test_several_workloads_with_the_same_refusal_are_one_finding():
    s = snap(
        events=[
            failed_create("prod", "web-1", PSA),
            failed_create("prod", "api-1", PSA),
            failed_create("staging", "job-1", PSA),
        ],
        replicasets=[rs("prod", "web-1", "web"), rs("prod", "api-1", "api")],
    )
    [f] = found(access.pods_forbidden_at_creation, s)
    assert "3 workloads" in f.title and len(f.evidence) <= 5


def test_missing_service_account_rbac_policy_and_priority_class_are_told_apart():
    cases = {
        NO_SA: "serviceaccount",
        'create Pod db-0 in StatefulSet db failed error: pods "db-0" is forbidden: User '
        '"system:serviceaccount:kube-system:'
        'statefulset-controller" cannot create resource "pods" in API group "" in the namespace "prod"': "RBAC",
        'Error creating: admission webhook "validate.kyverno.svc-fail" denied the request: resource Pod/prod/x was '
        "blocked due to the following policies require-labels: label team is required": "admission policy",
        'Error creating: pods "x-" is forbidden: no PriorityClass with name high-priority was found': "PriorityClass",
    }
    for message, word in cases.items():
        [f] = found(access.pods_forbidden_at_creation, snap(events=[failed_create("prod", "x-1", message)]))
        assert word.lower() in (f.title + f.cause).lower(), (word, f.title)


def test_other_failed_creates_old_events_and_satisfied_workloads_are_left_alone():
    quota = (
        'Error creating: pods "x-" is forbidden: exceeded quota: compute, requested: cpu=2, used: cpu=9, '
        "limited: cpu=10"
    )
    webhook = (
        'Error creating: Internal error occurred: failed calling webhook "x.example.io": failed to call webhook: '
        'Post "https://x.svc:443/validate?timeout=10s": context deadline exceeded'
    )
    s = snap(
        events=[
            failed_create("prod", "q-1", quota),
            failed_create("prod", "w-1", webhook),
            failed_create("prod", "old-1", PSA, ago=3 * 3600),
            failed_create("prod", "fixed-1", PSA),
            {"reason": "FailedCreate"},
            {"reason": "FailedCreate", "involvedObject": None, "message": None},
        ],
        replicasets=[rs("prod", "fixed-1", "fixed", want=3, have=3)],
    )
    assert found(access.pods_forbidden_at_creation, s) == [] and found(access.pods_forbidden_at_creation, snap()) == []


# ── ServiceAccounts that do not exist ────────────────────────────────────────


def sa(ns, sa_name):
    return {"metadata": {"namespace": ns, "name": sa_name}}


def workload(kind, ns, w_name, sa_name, want=2, have=0, age=DAY):
    tpl = {"spec": {"serviceAccountName": sa_name} if sa_name is not None else {}}
    st = {"availableReplicas": have, "readyReplicas": have}
    return {
        "metadata": {"namespace": ns, "name": w_name, "creationTimestamp": iso(age)},
        "spec": {"replicas": want, "template": tpl},
        "status": st,
    }


def sa_pod(ns, p_name, sa_name, age=DAY):
    return {
        "metadata": {"namespace": ns, "name": p_name, "creationTimestamp": iso(age)},
        "spec": {"serviceAccountName": sa_name},
        "status": {"phase": "Running"},
    }


def test_deployment_whose_service_account_is_gone_cannot_create_pods():
    s = snap(
        serviceaccounts=[sa("prod", "default")],
        pods=[],
        deployments=[workload("Deployment", "prod", "web", "web-sa"), workload("Deployment", "prod", "ok", "default")],
    )
    [f] = found(access.service_account_missing, s)
    assert f.severity == "broken" and "prod/web-sa" in f.title and "deployment/prod/web" in " ".join(f.evidence)
    assert f.command == "kubectl -n prod get serviceaccounts"


def test_running_pods_of_a_deleted_service_account_are_at_risk_not_broken():
    s = snap(
        serviceaccounts=[sa("prod", "default")],
        pods=[sa_pod("prod", "web-1", "gone"), sa_pod("prod", "web-2", "gone")],
        deployments=[workload("Deployment", "prod", "web", "gone", want=2, have=2)],
    )
    [f] = found(access.service_account_missing, s)
    assert f.severity == "at_risk" and "2 pods" in " ".join(f.evidence + [f.title, f.cause])


def test_service_accounts_that_exist_or_are_not_named_are_silent():
    s = snap(
        serviceaccounts=[sa("prod", "default"), sa("prod", "web-sa")],
        pods=[
            sa_pod("prod", "a", "web-sa"),
            sa_pod("prod", "b", ""),
            sa_pod("prod", "new", "late", age=60),
            {},
            {"spec": None},
        ],
        deployments=[
            workload("Deployment", "prod", "x", None),
            workload("Deployment", "prod", "y", "web-sa"),
            workload("Deployment", "prod", "z", "late", age=60),
            workload("Deployment", "prod", "off", "nope", want=0),
        ],
        namespaces=[],
    )
    assert found(access.service_account_missing, s) == [] and found(access.service_account_missing, snap()) == []


def test_a_terminating_namespace_and_unread_service_accounts_are_skipped():
    gone = {"metadata": {"name": "old", "deletionTimestamp": iso(60)}, "status": {"phase": "Terminating"}}
    s = snap(serviceaccounts=[], pods=[sa_pod("old", "p", "default")], namespaces=[gone])
    assert found(access.service_account_missing, s) == []


# ── certificate signing requests ─────────────────────────────────────────────


def csr(csr_name, signer, username, age=3600, conditions=None, certificate=None):
    return {
        "metadata": {"name": csr_name, "creationTimestamp": iso(age)},
        "spec": {"signerName": signer, "username": username, "groups": ["system:nodes"]},
        "status": {
            **({"conditions": conditions} if conditions else {}),
            **({"certificate": certificate} if certificate else {}),
        },
    }


SERVING = "kubernetes.io/kubelet-serving"
CLIENT = "kubernetes.io/kube-apiserver-client-kubelet"


def test_pending_kubelet_serving_requests_name_what_breaks():
    s = snap(
        certificatesigningrequests=[
            csr("csr-a", SERVING, "system:node:node-1"),
            csr("csr-b", SERVING, "system:node:node-2"),
            csr("csr-c", SERVING, "system:node:node-3", age=120),
        ],
        nodes=[{"metadata": {"name": "node-1"}}, {"metadata": {"name": "node-2"}}, {"metadata": {"name": "node-3"}}],
    )
    [f] = found(access.csr_pending, s)
    assert (
        f.severity == "broken"
        and "2 nodes" in f.title
        and "serving certificate" in f.title
        and "node-1" in text_of(f)
        and "node-3" not in text_of(f)
    )
    assert (
        "kubectl logs" in f.cause
        and "kubectl certificate approve" in f.next_step
        and f.command.startswith("kubectl get csr")
    )


def test_pending_kubelet_client_requests_join_or_renewal():
    s = snap(
        certificatesigningrequests=[
            csr("node-csr-1", CLIENT, "system:bootstrap:abcdef"),
            csr("csr-r", CLIENT, "system:node:node-1"),
        ],
        nodes=[{"metadata": {"name": "node-1"}}],
    )
    got = {f.severity: f for f in found(access.csr_pending, s)}
    assert set(got) == {"broken", "at_risk"}
    assert (
        "join" in got["broken"].title + got["broken"].cause and "renew" in got["at_risk"].title + got["at_risk"].cause
    )


def test_other_pending_requests_are_a_notice_only_after_a_day():
    s = snap(
        certificatesigningrequests=[
            csr("dev-alice", "kubernetes.io/kube-apiserver-client", "alice", age=2 * DAY),
            csr("dev-bob", "kubernetes.io/kube-apiserver-client", "bob", age=3600),
        ]
    )
    [f] = found(access.csr_pending, s)
    assert f.severity == "notice" and "alice" in text_of(f) and "bob" not in text_of(f)


def test_approved_denied_and_issued_requests_and_nulls_are_silent():
    ok = [{"type": "Approved", "status": "True", "reason": "AutoApproved"}]
    no = [{"type": "Denied", "status": "True", "reason": "Denied"}]
    s = snap(
        certificatesigningrequests=[
            csr("a", SERVING, "system:node:n", conditions=ok),
            csr("b", SERVING, "system:node:n", conditions=no),
            csr("c", CLIENT, "system:node:n", certificate="LS0t"),
            {},
            {"spec": None},
        ]
    )
    assert found(access.csr_pending, s) == [] and found(access.csr_pending, snap()) == []


# ── cert-manager ─────────────────────────────────────────────────────────────


def cert(
    ns,
    cert_name,
    *,
    issuer="letsencrypt",
    ready="False",
    reason="Failed",
    message="",
    age=DAY,
    not_after=None,
    renewal=None,
    issuing=None,
):
    conds = [{"type": "Ready", "status": ready, "reason": reason, "message": message}]
    if issuing:
        conds.append({"type": "Issuing", "status": "True", "reason": "Failed", "message": issuing})
    st = {
        "conditions": conds,
        **({"notAfter": not_after} if not_after else {}),
        **({"renewalTime": renewal} if renewal else {}),
    }
    return {
        "metadata": {"namespace": ns, "name": cert_name, "creationTimestamp": iso(age)},
        "spec": {"secretName": cert_name + "-tls", "issuerRef": {"name": issuer, "kind": "ClusterIssuer"}},
        "status": st,
    }


def test_certificates_that_cannot_be_issued_are_grouped_by_issuer():
    msg = (
        "The certificate request has failed to complete and will be retried: Failed to wait for order resource "
        '"web-tls-1-2" to become ready: order is in "errored" state: 429 urn:ietf:params:acme:error:rateLimited'
    )
    s = snap(
        certificates=[
            cert("prod", "web", issuing=msg),
            cert("prod", "api", issuing=msg),
            cert("prod", "fine", ready="True", reason="Ready"),
            cert("prod", "new", issuing=msg, age=300),
        ]
    )
    [f] = found(access.certificate_not_ready, s)
    assert f.severity == "broken" and "2 certificates" in f.title and "letsencrypt" in f.title
    assert "rateLimited" in " ".join(f.evidence) and f.command == "kubectl -n prod describe certificate web"


def test_certificate_with_no_status_means_cert_manager_is_not_looking():
    c = {
        "metadata": {"namespace": "prod", "name": "web", "creationTimestamp": iso(DAY)},
        "spec": {"issuerRef": {"name": "x"}},
        "status": {},
    }
    [f] = found(access.certificate_not_ready, snap(certificates=[c]))
    assert "no status" in f.title or "no status" in f.cause


def test_renewal_that_did_not_happen():
    late = cert("prod", "web", ready="True", reason="Ready", not_after=iso(-5 * DAY), renewal=iso(25 * DAY))
    on_time = cert("prod", "api", ready="True", reason="Ready", not_after=iso(-60 * DAY), renewal=iso(-30 * DAY))
    just_due = cert("prod", "db", ready="True", reason="Ready", not_after=iso(-10 * DAY), renewal=iso(600))
    [f] = found(access.certificate_renewal_overdue, snap(certificates=[late, on_time, just_due]))
    assert (
        f.severity == "at_risk" and "prod/web" in text_of(f) and "5 days" in text_of(f) and "prod/api" not in text_of(f)
    )
    expired = cert("prod", "web", ready="True", reason="Ready", not_after=iso(3600), renewal=iso(30 * DAY))
    [f] = found(access.certificate_renewal_overdue, snap(certificates=[expired]))
    assert f.severity == "broken" and "expired" in f.title


def test_certificates_without_dates_or_not_read_are_silent():
    s = snap(
        certificates=[cert("a", "b", ready="True", reason="Ready"), {}, {"status": None}, {"metadata": {"name": "x"}}]
    )
    assert (
        found(access.certificate_renewal_overdue, s) == []
        and found(access.certificate_not_ready, snap(certificates=[])) == []
    )


# ── caBundle certificates ────────────────────────────────────────────────────


def vwc(cfg_name, *bundles):
    return {
        "metadata": {"name": cfg_name},
        "webhooks": [
            {
                "name": f"h{i}.example.io",
                "clientConfig": {
                    "service": {"namespace": "x", "name": "y"},
                    **({"caBundle": b} if b is not None else {}),
                },
            }
            for i, b in enumerate(bundles)
        ],
    }


def test_expired_ca_bundle_of_a_webhook_and_an_apiservice():
    api = {
        "metadata": {"name": "v1beta1.metrics.k8s.io"},
        "spec": {"caBundle": b64(PEM_EXPIRED), "service": {"name": "m"}},
    }
    s = snap(
        validatingwebhookconfigurations=[vwc("policy", b64(PEM_EXPIRED))],
        mutatingwebhookconfigurations=[vwc("ok", b64(PEM_2055))],
        apiservices=[api],
    )
    [f] = found(access.ca_bundle_expiring, s)
    assert f.severity == "broken" and "2 " in f.title and "expired" in f.title
    assert "validatingwebhookconfiguration/policy" in text_of(f) and "apiservice/v1beta1.metrics.k8s.io" in text_of(f)
    assert "2020-02-01" in text_of(f)


def test_ca_bundle_that_runs_out_soon_is_graded_by_how_soon():
    s = snap(validatingwebhookconfigurations=[vwc("policy", b64(PEM_2027))])  # 13.5 days away
    [f] = found(access.ca_bundle_expiring, s)
    assert f.severity == "at_risk" and "13 days" in text_of(f)
    [f] = found(
        access.ca_bundle_expiring,
        snap(now=ts("2026-12-10T12:00:00Z"), validatingwebhookconfigurations=[vwc("policy", b64(PEM_2027))]),
    )
    assert f.severity == "notice"


def test_a_bundle_with_one_valid_ca_is_a_rotation_not_a_problem():
    s = snap(
        validatingwebhookconfigurations=[
            vwc("policy", b64(PEM_EXPIRED + PEM_2055)),
            vwc("none", None, ""),
            vwc("junk", "###", b64("hello")),
        ],
        apiservices=[
            {"metadata": {"name": "v1.x"}, "spec": {"insecureSkipTLSVerify": True, "caBundle": b64(PEM_EXPIRED)}},
            {"metadata": {"name": "v1.local"}, "spec": {}},
            {},
        ],
    )
    assert found(access.ca_bundle_expiring, s) == [] and found(access.ca_bundle_expiring, snap()) == []


# ── x509 errors ──────────────────────────────────────────────────────────────


def x509_event(message, kind="Pod", obj="p", ns="prod", ago=300, reason="Failed", count=None):
    return {
        "metadata": {"namespace": ns, "name": f"{obj}.x"},
        "type": "Warning",
        "reason": reason,
        "message": message,
        "involvedObject": {"kind": kind, "name": obj, "namespace": ns},
        "lastTimestamp": iso(ago),
        **({"count": count} if count else {}),
    }


EXPIRED = (
    'Internal error occurred: failed calling webhook "validate.example.io": failed to call webhook: Post '
    '"https://policy.policy.svc:443/validate?timeout=10s": tls: failed to verify certificate: x509: certificate '
    "has expired or is not yet valid: current time 2026-12-18T11:55:00Z is after 2026-12-17T10:00:00Z"
)


def test_expired_certificate_in_an_event_is_not_clock_skew():
    [f] = found(
        access.x509_errors, snap(events=[x509_event(EXPIRED, kind="ReplicaSet", obj="web-1", reason="FailedCreate")])
    )
    assert f.severity == "at_risk" and "expired" in f.title and "validate.example.io" in text_of(f)
    assert "clock" not in f.cause.lower()


def test_certificate_not_yet_valid_means_a_clock_problem():
    msg = (
        'Get "https://10.0.0.5:10250/containerLogs/x": x509: certificate has expired or is not yet valid: current time '
        "2026-12-18T11:55:00Z is before 2026-12-18T14:00:00Z"
    )
    [f] = found(access.x509_errors, snap(events=[x509_event(msg)]))
    assert "clock" in f.cause.lower() and "not yet valid" in f.title


def test_unknown_authority_and_name_mismatch_are_separate_findings():
    unknown = (
        'Failed to pull image "r.io/a:1": tls: failed to verify certificate: x509: certificate signed by '
        "unknown authority"
    )
    name_bad = (
        'Get "https://10.0.0.8:10250/metrics": x509: cannot validate certificate for 10.0.0.8 because it doesn\'t '
        "contain any IP SANs"
    )
    got = found(
        access.x509_errors,
        snap(events=[x509_event(unknown), x509_event(name_bad, obj="q"), x509_event(unknown, obj="r")]),
    )
    assert len(got) == 2
    kinds = " ".join(f.title for f in got)
    assert "unknown authority" in kinds and "name" in kinds


def test_x509_in_the_api_server_health_output():
    [f] = found(
        access.x509_errors,
        snap(
            health={
                "etcd": "failed: x509: certificate has expired or is not yet valid: current time "
                "2026-12-18T11:55:00Z is after 2026-12-01T00:00:00Z",
                "ping": "ok",
            }
        ),
    )
    assert "etcd" in text_of(f) and "expired" in f.title


def test_old_or_unrelated_events_are_not_x509_findings():
    s = snap(
        events=[
            x509_event(EXPIRED, ago=2 * 3600),
            x509_event("Back-off restarting failed container"),
            {},
            {"message": None},
        ]
    )
    assert found(access.x509_errors, s) == [] and found(access.x509_errors, snap()) == []


# ── real outages ─────────────────────────────────────────────────────────────


def test_outage_adevinta_kiam_credentials_leave_no_trace_in_the_api():
    """A015. Every request paid two extra AWS metadata calls because KIAM's default 15 minute credentials equal the
    AWS Java SDK's refresh threshold. Nothing of that is in the Kubernetes API: the pods are healthy, no event is
    written, and neither the KIAM flags nor the SDK setting say it is wrong. It showed only in a packet capture and
    in latency measured outside the cluster. So the honest test is that Sniffdog makes up no access problem here."""
    kiam = [
        {
            "metadata": {
                "namespace": "kube-system",
                "name": f"kiam-agent-{i}",
                "creationTimestamp": iso(30 * DAY),
                "labels": {"app": "kiam", "component": "agent"},
            },
            "spec": {
                "containers": [
                    {
                        "name": "kiam",
                        "image": "quay.io/uswitch/kiam:v3.5",
                        "args": ["agent", "--host-interface=cali+", "--gateway-timeout-creation=1s"],
                    }
                ],
                "serviceAccountName": "kiam-agent",
            },
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [{"name": "kiam", "ready": True, "restartCount": 0, "state": {"running": {}}}],
            },
        }
        for i in range(3)
    ]
    backend = {
        "metadata": {
            "namespace": "prod",
            "name": "be-851c76f696-alf8z",
            "creationTimestamp": iso(DAY),
            "annotations": {"iam.amazonaws.com/role": "arn:aws:iam::1:role/some_role"},
        },
        "spec": {"serviceAccountName": "be", "containers": [{"name": "be", "image": "registry.example.com/be:1"}]},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [{"name": "be", "ready": True, "restartCount": 0, "state": {"running": {}}}],
        },
    }
    s = snap(
        pods=kiam + [backend],
        events=[],
        serviceaccounts=[sa("kube-system", "kiam-agent"), sa("prod", "be")],
        certificatesigningrequests=[],
        certificates=[],
        validatingwebhookconfigurations=[],
        mutatingwebhookconfigurations=[],
        apiservices=[],
        deployments=[],
        statefulsets=[],
        daemonsets=[],
        jobs=[],
        cronjobs=[],
        replicasets=[],
    )
    mine = [c.fn for c in base._CHECKS.values() if c.fn.__module__ == access.__name__]
    assert len(mine) >= 8
    assert [f for fn in mine for f in fn(s)] == []


def test_every_access_check_survives_empty_and_null_snapshots():
    mine = [c.fn for c in base._CHECKS.values() if c.fn.__module__ == access.__name__]
    nulls = {k: [{}, {"metadata": None, "spec": None, "status": None}] for k in base.RESOURCES}
    for s in (snap(), snap(**nulls)):
        for fn in mine:
            assert list(fn(s)) == [], fn.__name__


# ── review fixes ─────────────────────────────────────────────────────────────

NO_ROUTE = (
    'failed to pull and unpack image "docker.io/library/redis:7": failed to resolve reference '
    '"docker.io/library/redis:7": failed to authorize: failed to fetch anonymous token: Get '
    '"https://auth.docker.io/token?scope=repository": dial tcp 3.2.1.1:443: i/o timeout'
)


def test_a_registry_nobody_can_reach_is_not_a_missing_pull_secret():
    for text in (
        NO_ROUTE,
        'Get "https://registry.corp/v2/": dial tcp: lookup registry.corp on 10.0.0.2:53: no such host',
        'Get "https://registry.corp/v2/": dial tcp 10.1.1.1:443: connect: connection refused',
        'Get "https://registry.corp/v2/": net/http: TLS handshake timeout',
    ):
        s = snap(
            pods=[pull_pod("shop", "red-1-x", "redis:7", text, reason="ErrImagePull")],
            serviceaccounts=[sa("shop", "default")],
        )
        assert found(access.image_pull_denied, s) == [] and found(access.image_pull_rate_limited, s) == []
        [f] = found(access.image_registry_unreachable, s)
        assert f.severity == "broken" and "can't be reached" in f.title and "credentials" in f.cause
        assert f.covers == {"shop/pod/red-1-x"} and f.namespaces == ["shop"]


def test_a_403_from_a_cloud_registry_points_at_the_node_identity_not_a_pull_secret():
    cases = {
        "123456789012.dkr.ecr.eu-west-1.amazonaws.com/app:1": "IAM role",
        "europe-docker.pkg.dev/proj/repo/app:1": "service account",
        "acme.azurecr.io/app:1": "AcrPull",
    }
    for image, word in cases.items():
        msg = f'failed to resolve reference "{image}": unexpected status from HEAD request: 403 Forbidden'
        s = snap(
            pods=[pull_pod("shop", "app-1-x", image, msg, reason="ErrImagePull")],
            serviceaccounts=[sa("shop", "default")],
        )
        [f] = found(access.image_pull_denied, s)
        assert word in f.cause and "pull secret is missing" not in f.cause, image
        assert word in f.next_step or "node" in f.next_step


def test_unreadable_service_accounts_are_unknown_not_none():
    img = "registry.example.com/team/app:1.2"
    s = snap(pods=[pull_pod("prod", "app-7d-aaa", img, REGISTRY_401, reason="ErrImagePull")])
    [f] = found(access.image_pull_denied, s)
    assert "no imagePullSecrets of their own" in f.cause and "not read" in f.cause and "none either" not in f.cause
    s.objects["serviceaccounts"] = [sa("prod", "default")]
    [f] = found(access.image_pull_denied, s)
    assert "none either" in f.cause


def test_a_certificate_that_renews_by_design_is_not_expiring():
    """Knative issues webhook certificates for 7 days and renews them in the last 24 hours."""
    fresh = snap(
        validatingwebhookconfigurations=[vwc("kn", b64(PEM_WEEK))], mutatingwebhookconfigurations=[], apiservices=[]
    )
    assert found(access.ca_bundle_expiring, fresh) == []  # 6.5 days left
    day_left = snap(now=ts("2026-12-24T04:00:00Z"), validatingwebhookconfigurations=[vwc("kn", b64(PEM_WEEK))])
    assert found(access.ca_bundle_expiring, day_left) == []  # 20 hours: where Knative renews
    late_resync = snap(now=ts("2026-12-24T09:30:00Z"), validatingwebhookconfigurations=[vwc("kn", b64(PEM_WEEK))])
    assert found(access.ca_bundle_expiring, late_resync) == []  # 14.5 hours: its resync period is 10 hours
    [f] = found(
        access.ca_bundle_expiring,
        snap(now=ts("2026-12-24T18:00:00Z"), validatingwebhookconfigurations=[vwc("kn", b64(PEM_WEEK))]),
    )
    assert f.severity == "at_risk"  # 6 hours left and still not renewed
    assert (
        found(
            access.ca_bundle_expiring,
            snap(now=ts("2026-12-10T12:00:00Z"), validatingwebhookconfigurations=[vwc("a", b64(PEM_2027))]),
        )[0].severity
        == "notice"
    )


def test_a_pending_request_that_a_later_one_replaced_is_not_pending():
    user = "system:node:n1"
    s = snap(
        certificatesigningrequests=[
            csr("csr-a", SERVING, user, age=40000),
            csr("csr-b", SERVING, user, age=30000),
            csr(
                "csr-c",
                SERVING,
                user,
                age=20000,
                certificate="LS0t",
                conditions=[{"type": "Approved", "status": "True"}],
            ),
        ]
    )
    assert found(access.csr_pending, s) == []
    still = snap(
        certificatesigningrequests=[
            csr("csr-a", SERVING, user, age=40000),
            csr("csr-b", SERVING, user, age=30000),
            csr("csr-d", SERVING, "system:node:n2", age=4000),
        ]
    )
    [f] = found(access.csr_pending, still)
    assert "2 nodes" in f.title and "n1" in text_of(f) and "n2" in text_of(f)
    assert len([e for e in f.evidence if "n1" in e]) == 1  # a node once, however many times it asked


def test_a_certificate_that_started_reissuing_seconds_ago_is_not_stuck():
    def recently(age_of_object, since):
        c = cert("shop", "web", age=age_of_object)
        c["status"]["conditions"][0]["lastTransitionTime"] = iso(since)
        return c

    assert found(access.certificate_not_ready, snap(certificates=[recently(5 * DAY, 20)])) == []
    [f] = found(access.certificate_not_ready, snap(certificates=[recently(5 * DAY, 2 * 3600)]))
    assert "1 certificate" in f.title and "2 h" in " ".join(f.evidence + [f.cause])


def test_one_old_x509_event_is_at_risk_and_a_repeating_recent_one_is_broken():
    [f] = found(access.x509_errors, snap(events=[x509_event(EXPIRED, ago=1500)]))
    assert f.severity == "at_risk"
    [f] = found(access.x509_errors, snap(events=[x509_event(EXPIRED, ago=120, count=1)]))
    assert f.severity == "at_risk"
    [f] = found(access.x509_errors, snap(events=[x509_event(EXPIRED, ago=120, count=9)]))
    assert f.severity == "broken"
    [f] = found(access.x509_errors, snap(events=[x509_event(EXPIRED, ago=1500, count=9)]))
    assert f.severity == "at_risk"


def checks_here():
    return {c.name: c for c in base._CHECKS.values() if c.fn.__module__ == access.__name__}


def test_ranks_namespaces_and_covers():
    ranks = {n: c.rank for n, c in checks_here().items()}
    assert ranks["image_pull_denied"] == ranks["image_pull_rate_limited"] == ranks["image_registry_unreachable"] == 20
    assert ranks["service_account_missing"] == 20 and ranks["pods_forbidden_at_creation"] == 25
    assert ranks["csr_pending"] == ranks["x509_errors"] == 50
    img = "registry.example.com/team/app:1.2"
    pods = [pull_pod(f"ns{i % 2}", f"app-{i}-x", img, REGISTRY_401, reason="ErrImagePull") for i in range(7)]
    [f] = found(access.image_pull_denied, snap(pods=pods, serviceaccounts=[sa("ns0", "default")]))
    assert len(f.covers) == 7 and "ns1/pod/app-1-x" in f.covers and f.namespaces == ["ns0", "ns1"]
    assert len(f.evidence) <= 5
    s = snap(
        serviceaccounts=[sa("prod", "default")],
        pods=[sa_pod("prod", "web-1", "gone")],
        deployments=[workload("Deployment", "prod", "web", "gone")],
    )
    [f] = found(access.service_account_missing, s)
    assert f.covers == {"prod/pod/web-1", "prod/deployment/web"} and f.namespaces == ["prod"]
    [f] = found(
        access.pods_forbidden_at_creation,
        snap(events=[failed_create("prod", "web-1", PSA)], replicasets=[rs("prod", "web-1", "web")]),
    )
    assert f.covers == {"prod/deployment/web"} and f.namespaces == ["prod"]
    [f] = found(access.certificate_not_ready, snap(certificates=[cert("shop", "web", issuing="x")]))
    assert f.namespaces == ["shop"]
    [f] = found(access.x509_errors, snap(events=[x509_event(EXPIRED, kind="Pod", obj="p", count=9)]))
    assert f.covers == {"prod/pod/p"} and f.namespaces == ["prod"]


def test_a_missing_service_account_explains_the_refused_pods():
    """One cause, one finding: the forbidden-creation finding covers the same workload and follows from the
    ServiceAccount finding."""
    s = snap(
        serviceaccounts=[sa("shop", "default")],
        pods=[],
        deployments=[workload("Deployment", "shop", "web", "gone", want=1, have=0)],
        replicasets=[rs("shop", "web-1", "web", want=1)],
        events=[failed_create("shop", "web-1", NO_SA.replace("prod/web-sa", "shop/gone").replace("web-sa", "gone"))],
    )
    report = base.run(s, only=["access"])
    assert [f.check for f in report.findings] == ["service_account_missing"]
    assert [a["check"] for a in report.findings[0].also] == ["pods_forbidden_at_creation"]


def test_a_pull_error_is_computed_once_for_all_three_pull_checks():
    img = "registry.example.com/team/app:1.2"
    s = snap(pods=[pull_pod("prod", "app-7d-aaa", img, REGISTRY_401, reason="ErrImagePull")])
    first = access._pull_groups(s)
    assert access._pull_groups(s) is first
    s.objects["pods"] = []  # replaced lists are a different state: not served from the cache
    assert access._pull_groups(s) == {} and access._pull_groups(snap(pods=[])) == {}


def test_shared_work_is_kept_on_the_snapshot_and_dies_with_it():
    """The MCP server runs for days and answers several requests at once: no module may hold on to a cluster."""
    from backend.harness.checks import access

    a, b = Snapshot(objects={"pods": []}), Snapshot(objects={"pods": []})
    assert access._pull_groups(a) is access._pull_groups(a) and access._pull_groups(a) is not access._pull_groups(b)
    assert not hasattr(access, "_PULL_CACHE")
