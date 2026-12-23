"""Short Kubernetes notes, matched to what a tool result shows and attached to it.

A small model on this machine knows less Kubernetes than the large ones, so the fact it needs is put next to the
evidence. Each note is one or two sentences with the page of the Kubernetes documentation that covers it.
"""

from __future__ import annotations

import re
from typing import NamedTuple

DOCS = "https://kubernetes.io/docs/"


class Note(NamedTuple):
    signal: str  # a regular expression, matched without case
    title: str
    text: str
    url: str


NOTES: tuple[Note, ...] = (
    Note(r"had untolerated taint|didn't tolerate", "Untolerated taint",
         "The nodes carry a taint the pod has no toleration for. Add a matching toleration to the pod, or remove the "
         "taint if the node should take it.", DOCS + "concepts/scheduling-eviction/taint-and-toleration/"),
    Note(r"insufficient (cpu|memory)", "Not enough room on the nodes",
         "Scheduling counts requests, not use. Lower the pod's requests, free capacity or add a node.",
         DOCS + "concepts/configuration/manage-resources-containers/"),
    Note(r"didn't match (pod's )?node (affinity|selector)", "Node selector or affinity matches nothing",
         "No node has the labels the pod asks for. Compare its nodeSelector and affinity with `kubectl get nodes "
         "--show-labels`.", DOCS + "concepts/scheduling-eviction/assign-pod-node/"),
    Note(r"unbound immediate persistentvolumeclaim|FailedBinding|no persistent volumes available",
         "Volume claim not bound",
         "The claim has no volume. Check the claim's events, that its StorageClass exists and that the class can "
         "provision, or that a matching PersistentVolume is free.", DOCS + "concepts/storage/persistent-volumes/"),
    Note(r"multi-attach error", "Volume still attached elsewhere",
         "A ReadWriteOnce volume is attached to another node, often one that died. It attaches once the old pod and "
         "its attachment are gone.", DOCS + "concepts/storage/persistent-volumes/"),
    Note(r"unauthorized: authentication required|pull access denied|no basic auth credentials",
         "Registry refused the pull",
         "The node has no right to pull this image. Create a docker-registry Secret and name it in imagePullSecrets.",
         DOCS + "tasks/configure-pod-container/pull-image-private-registry/"),
    Note(r"manifest unknown|manifest for .+ not found|repository does not exist", "Image tag not found",
         "The registry has no such image or tag. Check the spelling and the tag; rolling back restores the last "
         "good image.", DOCS + "concepts/containers/images/"),
    Note(r"CreateContainerConfigError|(secret|configmap) \"[^\"]+\" not found", "Missing Secret or ConfigMap",
         "The container names a Secret, ConfigMap or key that is not in this namespace. Create it, or fix the name in "
         "the pod spec.", DOCS + "tasks/configure-pod-container/configure-pod-configmap/"),
    Note(r"OOMKilled", "Killed for memory",
         "The container passed its memory limit (exit 137). Growth after garbage collection points to a leak; growth "
         "with traffic points to a limit that is too low.",
         DOCS + "concepts/configuration/manage-resources-containers/"),
    Note(r"liveness probe failed", "Liveness probe failing",
         "A failing liveness probe restarts the container. For a slow start use a startupProbe; check the probe's "
         "port and path.", DOCS + "tasks/configure-pod-container/configure-liveness-readiness-startup-probes/"),
    Note(r"readiness probe failed", "Readiness probe failing",
         "A pod that is not ready is left out of its Service's endpoints but is not restarted. Check the probe's port "
         "and path and what it depends on.",
         DOCS + "tasks/configure-pod-container/configure-liveness-readiness-startup-probes/"),
    Note(r"failed to allocate for range|no IP addresses available", "No pod IP left",
         "The node's pod address range is used up, or the network plugin is not releasing addresses. Check the CIDR "
         "size and the plugin's pods.", DOCS + "concepts/cluster-administration/networking/"),
    Note(r"low on resource: ephemeral-storage|DiskPressure", "Node short of disk",
         "Images, logs and emptyDir volumes fill the node disk and pods are evicted. Clean or rotate them, and set "
         "ephemeral-storage requests and limits.",
         DOCS + "concepts/scheduling-eviction/node-pressure-eviction/"),
    Note(r"NodeNotReady|node\b.*\bNotReady|Kubelet stopped posting", "Node not ready",
         "The control plane stopped hearing from the node's kubelet. Check the node's conditions, the kubelet and "
         "container runtime, disk and network.", DOCS + "tasks/debug/debug-cluster/"),
    Note(r"failed calling webhook", "Admission webhook unreachable",
         "The API server could not reach an admission webhook, so writes fail. Check the webhook's Service and pods, "
         "and its failurePolicy.", DOCS + "reference/access-authn-authz/extensible-admission-controllers/"),
    Note(r"exceeded quota", "Namespace quota reached",
         "A ResourceQuota blocks the new object. Lower its requests, remove what is unused or raise the quota.",
         DOCS + "concepts/policy/resource-quotas/"),
    Note(r"is forbidden: User \"system:serviceaccount", "Service account lacks a permission",
         "RBAC has no rule for this. Grant exactly that verb and resource with a Role and a RoleBinding.",
         DOCS + "reference/access-authn-authz/rbac/"),
    Note(r"violate the pod's disruption budget", "Disruption budget blocks eviction",
         "The PodDisruptionBudget allows no more pods down. Add replicas or relax minAvailable/maxUnavailable.",
         DOCS + "tasks/run-application/configure-pdb/"),
    Note(r"violates PodSecurity", "Pod Security rejection",
         "The namespace's Pod Security level refuses the spec. Set the securityContext fields the message names.",
         DOCS + "concepts/security/pod-security-standards/"),
    Note(r"x509: certificate has expired", "Expired certificate",
         "A certificate in the path has expired. For cluster certificates on kubeadm use `kubeadm certs renew`; for "
         "an app's, check its issuer.", DOCS + "tasks/administer-cluster/kubeadm/kubeadm-certs/"),
)


def notes_for(text: str, limit: int = 2) -> list[Note]:
    return [note for note in NOTES if re.search(note.signal, text, re.I)][:limit]


def _heading(note: Note) -> str:
    return f"Kubernetes reference: {note.title}."


def reference_notes():
    """Agent middleware: the matching notes follow a tool's result, each once in a conversation."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    def add(request, reply):
        if not isinstance(reply, ToolMessage) or not isinstance(reply.content, str):
            return reply
        said = "\n".join(str(getattr(m, "content", "")) for m in request.state.get("messages", []))
        new = [n for n in notes_for(reply.content) if _heading(n) not in said]
        if not new:
            return reply
        extra = "".join(f"\n\n{_heading(n)} {n.text} ({n.url})" for n in new)
        return reply.model_copy(update={"content": reply.content + extra})

    class ReferenceNotes(AgentMiddleware):
        def wrap_tool_call(self, request, handler):
            return add(request, handler(request))

        async def awrap_tool_call(self, request, handler):
            return add(request, await handler(request))

    return ReferenceNotes()
