"""What Sniffdog has to be allowed to do, asked of the cluster before it starts.

A right that is missing in the middle of a test ends the test without an answer, and the proposal is used up. So whoever may
not run one hears it before anything starts, and the proposal waits.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from . import kinds, kube

RBAC = "rbac.authorization.k8s.io"
# (verb, resource, API group). The patch is a dry run of the change; the job removes the copies if this machine goes away.
ON_A_COPY = (("create", "deployments", "apps"), ("patch", "deployments", "apps"), ("delete", "deployments", "apps"),
             ("get", "deployments/status", "apps"), ("create", "jobs", "batch"), ("delete", "jobs", "batch"))
DIRECTLY = {"patch_service": ("patch", "services", ""),
            "patch_configmap": ("patch", "configmaps", ""), "patch_quota": ("patch", "resourcequotas", ""),
            "patch_networkpolicy": ("patch", "networkpolicies", "networking.k8s.io")}
# the undo timer in the cluster: its CronJobs, the account they run as, and the Jobs that try it out (reading one says how that went)
# and clear it away
UNDO_TIMER = (("create", "cronjobs", "batch"), ("delete", "cronjobs", "batch"), ("create", "jobs", "batch"), ("get", "jobs", "batch"),
              ("create", "serviceaccounts", ""),
              ("create", "roles", RBAC), ("create", "rolebindings", RBAC))
UNDO_COPY = (("create", "secrets", ""), ("create", "configmaps", ""))  # one of them holds what goes back
HOW_TO_GET_THEM = "https://sniffdog.dev/docs/install#permissions"


def missing(api, namespace: str, needed) -> dict[str, list[str]]:
    """{resource: verbs} this account lacks there. What the cluster won't say is not called missing."""
    needed = list(dict.fromkeys(needed))
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(lambda n: kube.can_i(api, n[0], n[1], n[2], namespace), needed))
    out: dict[str, list[str]] = {}
    for (verb, resource, _), allowed in zip(needed, answers):
        if allowed is False:
            out.setdefault(resource, []).append(verb)
    return out


def missing_for_undo(api, namespace: str) -> dict[str, list[str]]:
    """What this account lacks there to leave an undo in the cluster."""
    lacks = missing(api, namespace, (*UNDO_TIMER, *UNDO_COPY))
    either = {resource for _, resource, _ in UNDO_COPY}
    if not either <= set(lacks):
        return {resource: verbs for resource, verbs in lacks.items() if resource not in either}
    return {**{r: v for r, v in lacks.items() if r not in either}, "secrets or configmaps": ["create"]}


def words(lacks: dict[str, list[str]]) -> str:
    """{"deployments": ["create", "delete"]} -> "create and delete on deployments"."""
    return "; ".join(f"{' and '.join([', '.join(v[:-1]), v[-1]] if len(v) > 1 else v)} on {r}" for r, v in lacks.items())


def for_change(actions: list[dict], on_a_copy: bool) -> list[tuple[str, str, str]]:
    """What the actions of a contract need: to be tested on a copy, or to be made to the workload itself or some of its pods."""
    if on_a_copy:
        return list(ON_A_COPY)
    out = []
    for a in actions:
        workload = f"{kinds.split(a.get('target') or '')[0]}s"
        out.append(DIRECTLY.get(a["kind"]) or ("patch", f"{workload}/scale" if a["kind"] == "scale_deployment" else workload, "apps"))
    return out
