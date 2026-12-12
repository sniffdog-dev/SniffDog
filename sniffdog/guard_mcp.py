"""The guard, for the other road to a cluster: MCP servers.

An agent with a Kubernetes MCP server does not type `kubectl patch`; it calls a tool named `kubectl_patch`,
`resources_create_or_update` or `call_kubectl`. This module reads such a call the way ``guard`` reads a shell
command: is it a read, a change, or a change the referee can test on a copy? It knows the tools of the common
servers by name (containers/kubernetes-mcp-server, Flux159/mcp-server-kubernetes, Azure aks-mcp, the AWS EKS and
Google GKE servers, Argo CD, Flux, and the ones that take a raw kubectl or helm command), and reads the rest by
the words in their names when the server is plainly a Kubernetes one.

Like the rest of the guard it is a safety net for honest mistakes, not a boundary: a server it has never heard of,
under a name that says nothing, passes unseen. Standard library only.
"""

from __future__ import annotations

import json
import re
import shlex

from . import guard as G

OURS = re.compile(r"(^|_)sniffdog$")
SERVER_WORDS = ("kube", "k8s", "helm", "argo", "flux", "openshift", "rancher", "kubectl")
SERVER_TOKENS = {"eks", "aks", "gke", "oc", "okd"}

# tools that carry a command line: the program it is for, and where the line is
RAW = {
    "call_kubectl": ("kubectl", ("args", "command")), "execute_kubectl": ("kubectl", ("command",)),
    "run_kubectl_command": ("kubectl", ("command", "args", "cmd")), "kubectl": ("kubectl", ("command", "args", "cmd")),
    "call_helm": ("helm", ("args", "command")), "execute_helm": ("helm", ("command",)),
    "helm": ("helm", ("command", "args", "cmd")),
    "execute_argocd": ("argocd", ("command",)), "execute_istioctl": ("istioctl", ("command",)),
}
SHELLS = {"bash": ("command", "cmd", "script"), "shell": ("command", "cmd", "script")}  # only on a Kubernetes server
OTHER_CLI_WRITES = {
    "argocd": {"sync", "delete", "create", "set", "unset", "rollback", "patch", "patch-resource", "delete-resource",
               "terminate-op", "add", "rm", "edit", "run", "restart"},
    "istioctl": {"install", "upgrade", "uninstall", "apply", "delete", "set", "remove"},
}

# tools that always change the cluster: what they do, in kubectl's word
WRITES = {
    # Flux159/mcp-server-kubernetes (also Docker's mcp/kubernetes)
    "kubectl_apply": "apply", "kubectl_create": "create", "kubectl_delete": "delete", "kubectl_patch": "patch",
    "kubectl_scale": "scale", "install_helm_chart": "helm install", "upgrade_helm_chart": "helm upgrade",
    "uninstall_helm_chart": "helm uninstall", "helm_template_apply": "apply", "helm_template_uninstall": "delete",
    "node_management": "node", "cleanup_pods": "delete",
    # containers/kubernetes-mcp-server
    "resources_create_or_update": "apply", "resources_delete": "delete", "pods_delete": "delete", "pods_run": "run",
    "helm_install": "helm install", "helm_uninstall": "helm uninstall", "kiali_manage_istio_config": "apply",
    "vm_lifecycle": "patch", "vm_create": "create", "vm_clone": "create", "vm_create_from_template": "create",
    # AWS EKS, Google GKE
    "apply_yaml": "apply", "apply_k8s_manifest": "apply", "patch_k8s_resource": "patch",
    "delete_k8s_resource": "delete", "gke_deploy": "apply",
    # Argo CD, Flux
    "sync_application": "sync", "create_application": "create", "update_application": "patch",
    "delete_application": "delete", "run_resource_action": "patch",
    "reconcile_flux_resource": "sync", "suspend_flux_reconciliation": "patch", "resume_flux_reconciliation": "patch",
    "apply_kubernetes_manifest": "apply", "patch_kubernetes_resource": "patch",
    "delete_kubernetes_resource": "delete", "install_flux_instance": "apply",
    # reza-gholizade/k8s-mcp-server, Rancher
    "createorupdateresource": "apply", "createresourceyaml": "apply", "deleteresource": "delete",
    "rolloutrestart": "rollout restart", "helminstall": "helm install", "helmupgrade": "helm upgrade",
    "helmrollback": "helm rollback", "helmuninstall": "helm uninstall",
    "kubernetes_create": "create", "kubernetes_patch": "patch", "kubernetes_delete": "delete", "k8s_run": "run",
}
# tools whose names could belong to anything: a change only on a server that is plainly a Kubernetes one
WRITES_ON_KUBE_SERVER = {
    "apply_resource": "apply", "post_resource": "create", "delete_resource": "delete",
    "create_cluster": "create", "update_cluster": "patch", "delete_cluster": "delete",
    "create_node_pool": "create", "update_node_pool": "patch", "delete_node_pool": "delete",
}
# changes `sniffdog try` cannot put back: GitOps syncs, nodes, bare pods, whole clusters
NO_TIMER = {"sync_application", "create_application", "update_application", "delete_application",
            "run_resource_action", "reconcile_flux_resource", "suspend_flux_reconciliation",
            "resume_flux_reconciliation", "install_flux_instance", "node_management", "pods_delete", "pods_run",
            "cleanup_pods", "vm_lifecycle", "vm_create", "vm_clone", "vm_create_from_template", "manage_eks_stacks"}
PASS = {"pods_exec", "exec_in_pod", "kubernetes_exec", "k8s_exec_command", "port_forward", "stop_port_forward",
        "cleanup", "set_kubeconfig_context", "kubectl_context", "kubectl_reconnect", "ping"}

TOOL_WORDS = {"kubectl", "k8s", "kubernetes", "kube", "helm", "argocd", "flux", "pod", "pods", "deployment",
              "deployments", "namespace", "namespaces", "rollout", "manifest", "daemonset", "statefulset", "configmap",
              "hpa"}
READ_VERBS = {"get", "list", "describe", "read", "show", "view", "find", "search", "query", "explain", "logs", "log",
              "top", "events", "watch", "status", "history", "diff", "check", "analyze", "analyse", "ping", "version",
              "context", "info", "inspect", "lint", "template", "validate", "wait", "fetch", "lookup", "count",
              "summary", "summarize", "discover", "generate", "render", "exec", "forward", "connect", "test"}
WRITE_VERBS = {"apply", "create", "delete", "patch", "update", "replace", "scale", "restart", "rollback", "install",
               "upgrade", "uninstall", "drain", "cordon", "uncordon", "taint", "label", "annotate", "sync",
               "reconcile", "suspend", "resume", "edit", "set", "remove", "deploy", "undo", "cleanup", "evict",
               "terminate", "kill", "purge", "destroy", "expose", "autoscale", "pause", "promote", "abort"}

KIND_ARGS = ("resourceType", "kind", "resource_type", "resourceKind", "type")
NAME_ARGS = ("name", "resourceName", "resource_name", "applicationName", "nodeName", "releaseName", "release_name")
NAMESPACE_ARGS = ("namespace", "applicationNamespace", "ns")
BODY_ARGS = ("manifest", "patchData", "patch", "body", "resource", "yaml_content", "yaml", "application", "content")
DRY_ARGS = ("dryRun", "dry_run", "dryrun")
CONTEXT_ARGS = ("context", "kubeContext", "kube_context")


def split(tool_name: str) -> tuple[str, str] | None:
    """`mcp__<server>__<tool>` → (server, tool); None for anything else."""
    parts = (tool_name or "").split("__")
    if len(parts) < 3 or parts[0] != "mcp" or not parts[1] or not parts[2]:
        return None
    return parts[1], "__".join(parts[2:])


def words_of(name: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()) if w]


def kube_server(server: str) -> bool:
    low = server.lower()
    return any(w in low for w in SERVER_WORDS) or bool(SERVER_TOKENS & set(words_of(server)))


def _first(args: dict, names: tuple[str, ...]):
    for n in names:
        if args.get(n) not in (None, "", [], {}):
            return args[n]
    return None


def _truthy(value) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() in ("true", "1", "yes", "client", "server", "all"))


def _line(value) -> str | None:
    """A command line from a tool argument: a string as it is, a list of words joined safely."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return " ".join(shlex.quote(str(v)) for v in value)
    return None


def _body_text(value) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value if isinstance(value, str) else ""


def _namespace(args: dict, body) -> object:
    if _truthy(args.get("allNamespaces")) or _truthy(args.get("all_namespaces")):
        return G.ALL_NAMESPACES
    named = _first(args, NAMESPACE_ARGS)
    if isinstance(named, str):
        return named
    if isinstance(body, dict):
        ns = (body.get("metadata") or {}).get("namespace") if isinstance(body.get("metadata"), dict) else None
        return ns if isinstance(ns, str) else None
    found = set(re.findall(r"^\s*\"?namespace\"?:\s*[\"']?([a-z0-9][a-z0-9.-]*)", _body_text(body), re.M))
    return found.pop() if len(found) == 1 else None


def patch_proposal(kind, name, namespace, body) -> dict | None:
    """A patch to one Deployment that changes only its containers' image, env or resources, as submit_fix
    arguments. Anything else in the patch (replicas, labels, volumes, a JSON-patch list) means no proposal."""
    if not isinstance(kind, str) or kind.lower() not in G.DEPLOYMENT or not isinstance(name, str) or not name:
        return None
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    try:
        if not isinstance(body, dict) or set(body) != {"spec"} or set(body["spec"]) != {"template"} \
                or set(body["spec"]["template"]) != {"spec"} or set(body["spec"]["template"]["spec"]) != {"containers"}:
            return None
        containers = body["spec"]["template"]["spec"]["containers"]
    except (TypeError, KeyError):
        return None
    if not isinstance(containers, list) or not 1 <= len(containers) <= 3:
        return None
    change = []
    for c in containers:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or set(c) - {"name", "image", "env", "resources"}:
            return None
        item: dict = {"container": c["name"]}
        if c.get("image"):
            if not isinstance(c["image"], str):
                return None
            item["image"] = c["image"]
        if c.get("env"):
            env = {}
            for e in c["env"] if isinstance(c["env"], list) else [None]:
                if not isinstance(e, dict) or set(e) != {"name", "value"} or not isinstance(e["value"], str):
                    return None  # valueFrom, $patch directives: not something to guess at
                env[e["name"]] = e["value"]
            item["env"] = env
        if c.get("resources"):
            res = c["resources"]
            if not isinstance(res, dict) or set(res) - {"limits", "requests"}:
                return None
            for section, values in res.items():
                if not isinstance(values, dict) or set(values) - {"cpu", "memory"} \
                        or not all(isinstance(v, str) for v in values.values()):
                    return None
            item["resources"] = {k: dict(v) for k, v in res.items() if v}
        if len(item) == 1:
            return None
        change.append(item)
    workload = {"namespace": namespace, "deployment": name} if isinstance(namespace, str) and namespace else \
        {"deployment": name}
    return {"workload": workload, "change": change}


def _raw(program: str, line: str) -> G.Hit | None:
    """A command line handed to a tool, judged like the same line in a shell."""
    line = line.strip()
    if not line:
        return None
    tokens = G._tokens(line)
    if program and (not tokens or G._program(tokens[0]) not in ({program} | (G.KUBE if program == "kubectl" else set()))):
        line = f"{program} {line}"
    if program in OTHER_CLI_WRITES:
        words = [t for t in G._tokens(line)[1:] if not t.startswith("-")][:3]
        if set(words) & OTHER_CLI_WRITES[program] and not G._dry_run(G._tokens(line)):
            return G.Hit(line, timer=False)
        return None
    return G.classify(line)


def _generic(args: dict) -> G.Hit | None:
    """Flux159's kubectl_generic: a kubectl command given in pieces."""
    tokens = ["kubectl"]
    for key in ("command", "subCommand", "resourceType", "name"):
        if isinstance(args.get(key), str) and args[key]:
            tokens += G._tokens(args[key])
    if isinstance(args.get("namespace"), str) and args["namespace"]:
        tokens += ["-n", args["namespace"]]
    extra = args.get("args")
    if isinstance(extra, list):
        tokens += [str(a) for a in extra]
    flags = args.get("flags")
    if isinstance(flags, dict):
        for k, v in flags.items():
            flag = k if str(k).startswith("-") else ("--" if len(str(k)) > 1 else "-") + str(k)
            tokens.append(flag if v is True else f"{flag}={v}")
    elif isinstance(flags, list):
        tokens += [str(f) for f in flags]
    return G._classify_segment(tokens)


def _verb(tool: str, low: str, server: str, args: dict) -> str | None:
    """What a structured tool does to the cluster, in kubectl's word; None when it only reads."""
    if low in PASS:
        return None
    if low in WRITES:
        return WRITES[low]
    if low == "kubectl_rollout":
        sub = str(args.get("subCommand") or "").lower()
        return None if sub in G.ROLLOUT_READS else f"rollout {sub}".strip()
    if low == "resources_scale":
        return "scale" if args.get("scale") is not None else None
    if low == "manage_k8s_resource":
        op = str(args.get("operation") or "").lower()
        return None if op in ("read", "get", "list", "") else {"replace": "replace", "create": "create",
                                                              "delete": "delete"}.get(op, "patch")
    if low == "manage_eks_stacks":
        op = str(args.get("operation") or "").lower()
        return {"deploy": "apply", "delete": "delete"}.get(op)
    on_kube = kube_server(server)
    if low in WRITES_ON_KUBE_SERVER:
        return WRITES_ON_KUBE_SERVER[low] if on_kube else None
    words = words_of(tool)
    if not (on_kube or TOOL_WORDS & set(words)) or {"context", "kubeconfig"} & set(words):
        return None
    for w in words:  # the first word that says what it does decides: `get_resource_actions` reads
        if w in READ_VERBS:
            return None
        if w in WRITE_VERBS:
            return w
    return None


def classify(tool_name: str, tool_input: dict | None) -> G.Hit | None:
    """What this MCP tool call would change on a live cluster, or None (a read, a dry run, not a cluster tool)."""
    parsed = split(tool_name)
    if parsed is None:
        return None
    server, tool = parsed
    if OURS.search(server.lower()):
        return None
    args = tool_input if isinstance(tool_input, dict) else {}
    low = tool.lower()
    context = _first(args, CONTEXT_ARGS)
    if isinstance(context, str) and context.startswith("sniffdog-sandbox-") \
            and G._live_sandbox("sbx-" + context.removeprefix("sniffdog-sandbox-")):
        return None  # the agent's own walled sandbox: only the virtual cluster changes

    hit: G.Hit | None = None
    if low in RAW or (low in SHELLS and kube_server(server)):
        program, where = RAW[low] if low in RAW else ("", SHELLS[low])
        line = next((ln for ln in (_line(args.get(k)) for k in where) if ln), None)
        hit = _raw(program, line) if line else None
    elif low == "kubectl_generic":
        hit = _generic(args)
    if hit is not None or low in RAW or low in SHELLS or low == "kubectl_generic":
        if hit is not None:
            hit.tool, hit.namespace = f"{server}: {tool}", G._namespace_of(hit.segment)
        return hit

    verb = _verb(tool, low, server, args)
    if verb is None or any(_truthy(args.get(k)) for k in DRY_ARGS):
        return None
    body = _first(args, BODY_ARGS)
    kind, name = _first(args, KIND_ARGS), _first(args, NAME_ARGS)
    if isinstance(kind, str) and ("\n" in kind or "apiVersion" in kind):
        kind = None  # `resource` holding a whole manifest
    if low in ("pods_delete", "pods_run", "cleanup_pods"):
        kind = "pod"
    namespace = _namespace(args, body)
    target = "/".join(str(x) for x in (kind, name) if isinstance(x, str) and x)
    where = "" if not isinstance(namespace, str) else f" -n {namespace}"
    hit = G.Hit(f"{tool} {target}{where}".replace("  ", " ").strip(), tool=f"{server}: {tool}")
    hit.namespace = namespace
    hit.timer = not (low in NO_TIMER or low in WRITES_ON_KUBE_SERVER and "resource" not in low
                     or (isinstance(kind, str) and kind.lower() in G.PODS | {"node", "nodes", "namespace", "namespaces"}))
    if verb == "patch":
        hit.proposal = patch_proposal(kind, name, namespace, body)
    return hit


def read_target(tool_name: str, tool_input: dict | None) -> tuple[str | None, str] | None:
    """The (namespace, workload) a read-only MCP call looks at, when it names one deployment or pod."""
    parsed = split(tool_name)
    args = tool_input if isinstance(tool_input, dict) else {}
    if parsed is None or OURS.search(parsed[0].lower()):
        return None
    server, tool = parsed
    low = tool.lower()
    if low in RAW:
        program, where = RAW[low]
        line = next((ln for ln in (_line(args.get(k)) for k in where) if ln), None)
        if not line or program != "kubectl":
            return None
        tokens = G._tokens(line)
        return G.read_target(line if tokens and G._program(tokens[0]) in G.KUBE else f"kubectl {line}")
    if not (kube_server(server) or TOOL_WORDS & set(words_of(tool))):
        return None
    name, kind = _first(args, NAME_ARGS), _first(args, KIND_ARGS)
    if not isinstance(name, str):
        return None
    words = set(words_of(tool))
    if isinstance(kind, str) and kind.lower() in G.DEPLOYMENT:
        workload = name
    elif (isinstance(kind, str) and kind.lower() in G.PODS) or words & {"pod", "pods"}:
        workload = G.workload_of_pod(name)
    else:
        return None
    namespace = _first(args, NAMESPACE_ARGS)
    return (namespace if isinstance(namespace, str) else None, workload) if workload else None
