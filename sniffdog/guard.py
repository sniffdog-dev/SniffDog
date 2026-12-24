"""`sniffdog-guard`: the Claude Code hook that keeps untested changes off a live cluster.

It reads the hook event on stdin. Before a tool call (PreToolUse) it looks at shell commands (Bash or PowerShell)
and at calls to Kubernetes MCP servers (``guard_mcp``): the two roads an agent has to a cluster. Reads and dry runs
pass silently. A change is either redirected to the referee (an image, env or resources change to one deployment,
which Sniffdog can test on a copy; Claude gets the ready-made submit_fix arguments), pointed to the undo timer
(`sniffdog try`: the person is asked, and the change reverts by itself unless they keep it), or put to the person.
The first time a session reads a workload it is told what Sniffdog remembers about it: the fixes already tried
there and how they went. At the start of a session (SessionStart) it says what is open on this machine: fixes
waiting for a decision, verdicts that came in, changes on an undo timer, notes the person asked to keep.
On a Sniffdog Team it also says who else is on a workload right now and what teammates shared about it, and with the
next prompt (UserPromptSubmit) what is new: an answer, a hand-off, a sign-off. All of it is read from small files the
add-on keeps fresh; the guard itself never uses the network.
Before a manifest is edited it checks for scars (``scars``): an image, setting or limit that a real test found harmful is
pointed out before it is written again. And when the agent ends its turn (Stop) saying that a workload it changed is fixed
while nothing proved it, it is sent back once to say what is known.

A cluster that kind, k3d, minikube, Docker Desktop or the like runs on this machine is there to try things out: in auto mode
changes to it pass when the command names it (--context kind-dev), and the agent is told to do that. The current context is not
enough: the shell in which the command runs may have another kubeconfig than this hook.

Modes (SNIFFDOG_GUARD): auto (default) sends what the referee can test to it and everything else to the undo
timer, asking the person; block denies every cluster change; ask asks about every one; off does nothing. In every
mode but off, an agent making a decision that belongs to a person (`sniffdog review --approve`, `sniffdog referee
approve|promote`, `sniffdog try keep`, starting a `sniffdog tune`) is denied: those commands are for a person at a
terminal.
A change wrapped in `sniffdog try` is put to the person in auto mode: the undo timer is the way back. kubectl
aimed explicitly at a live agent sandbox (its kubeconfig under ~/.sniffdog/sandboxes or its sniffdog-sandbox-*
context) passes: only the virtual cluster changes.

This is a safety net for an agent's honest mistakes, not a security boundary. It reads shell commands and the
MCP tools it knows: a change made by a script, an unknown tool or a direct API call is invisible to it, and so
are commands it cannot parse. Give the agent a read-only kubeconfig when it must not be able to change the
cluster at all.

Standard library only: it runs before every shell command, so it has to start fast. It never fails
the tool call: on any error it prints nothing and exits 0.
"""

from __future__ import annotations

import json
import os
import re
import sys

MODES = ("auto", "block", "ask", "off")
SHELL_TOOLS = {"Bash", "PowerShell"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit"}
# patterns stay text until one is needed: this module starts before every command, and preparing them all takes time
A_DEPLOYMENT = r"(?i)(?:deployments?|deploy)(?:\.apps)?[/ ]([a-z0-9][a-z0-9.-]*)"

KUBE = {"kubectl", "oc", "k", "kubecolor"}  # "k" is the usual alias; it only matters with a write verb
KUBE_VALUE_FLAGS = {"-n", "--namespace", "--context", "--cluster", "--kubeconfig", "--user", "-s", "--server",
                    "--token", "--as", "--as-group", "--as-uid", "--request-timeout", "--cache-dir", "-v", "--v", "--vmodule",
                    "--certificate-authority", "--client-certificate", "--client-key", "--tls-server-name", "--profile"}
KUBE_WRITES = {"apply", "create", "replace", "patch", "edit", "delete", "scale", "autoscale", "label", "annotate",
               "set", "rollout", "cordon", "uncordon", "drain", "taint", "expose", "run", "debug", "certificate", "auth"}
KUBE_READS = {"get", "describe", "logs", "top", "explain", "version", "config", "diff", "wait", "events",
              "api-resources", "api-versions", "cluster-info", "completion", "plugin", "kustomize", "port-forward",
              "proxy", "attach", "exec", "cp", "options", "help", "rsh", "rsync"}
KUBE_VERBS = KUBE_WRITES | KUBE_READS
ONLY_THESE_WRITE = {"certificate": {"approve", "deny"}, "auth": {"reconcile"}}  # the rest of these two verbs reads
NEVER_WRITE = {"apply": {"view-last-applied"}, "create": {"token"}, "rollout": {"status", "history"}}
OC_WRITES = {"new-app", "new-build", "new-project", "start-build", "cancel-build", "import-image", "tag", "idle", "rollback"}
OC_ADM_WRITES = {"drain", "cordon", "uncordon", "taint", "upgrade", "prune", "migrate", "reboot-machine-config-pool"}
ROLLOUT_READS = NEVER_WRITE["rollout"]
# kubectl plugins: the first word that says what it does decides; these say nothing about a change by themselves
HARMLESS_PLUGINS = {"krew", "ctx", "ns", "neat", "tree", "who-can", "access-matrix", "stern", "get-all", "konfig", "images"}
HELM_WRITES = {"install", "upgrade", "rollback", "uninstall", "delete", "del", "un"}
HELM_VALUE_FLAGS = {"-n", "--namespace", "--kube-context", "--kubeconfig", "--kube-apiserver", "--kube-token", "--kube-as-user",
                    "--kube-as-group", "--kube-ca-file", "--kube-tls-server-name", "--registry-config", "--repository-cache",
                    "--repository-config", "--burst-limit", "--qps"}
READ_WORDS = {"get", "list", "ls", "describe", "show", "view", "status", "diff", "history", "logs", "log", "events", "wait",
              "manifests", "version", "login", "logout", "context", "template", "lint", "check", "analyze", "tree", "trace",
              "stats", "build", "render", "validate", "plan", "explain", "dashboard", "completion", "help", "top", "test"}
WRITE_WORDS = {"apply", "create", "delete", "patch", "update", "replace", "scale", "restart", "rollback", "install", "upgrade",
               "uninstall", "drain", "cordon", "uncordon", "taint", "sync", "reconcile", "suspend", "resume", "edit", "set",
               "remove", "undo", "evict", "terminate", "destroy", "pause", "promote", "abort", "retry", "renew", "approve",
               "deny", "hibernate", "fencing", "modify", "reload", "node-shell"}
# other programs that change a cluster, by the word that says so. Nothing puts their changes back: the person is asked.
OTHER_CLI_WRITES = {
    "argocd": {"sync", "delete", "create", "set", "unset", "rollback", "patch", "patch-resource", "delete-resource",
               "terminate-op", "add", "rm", "edit", "run", "restart"},
    "flux": {"reconcile", "suspend", "resume", "create", "delete", "bootstrap", "install", "uninstall"},
    "istioctl": {"install", "upgrade", "uninstall", "apply", "delete", "set", "remove"},
    "cilium": {"install", "upgrade", "uninstall", "enable", "disable"},
    "helmfile": {"apply", "sync", "destroy", "delete"},
    "skaffold": {"run", "dev", "debug", "deploy", "delete", "apply"},
    "velero": {"create", "delete"},
    "eksctl": {"create", "delete", "scale", "upgrade", "drain", "update", "replace", "enable", "associate", "set", "unset"},
}
CLOUDS = {"aws", "gcloud", "az"}
TERRAFORMS = {"terraform", "tofu", "terragrunt", "pulumi"}
TERRAFORM_WRITES = {"apply", "destroy", "import", "taint", "untaint", "refresh", "up", "down"}
A_CLUSTER_IN_CODE = (
    r"kubernetes_|helm_release|kubectl_manifest|aws_eks|google_container_|azurerm_kubernetes|argocd_|flux_|"
    r"provider\s+\"(?:kubernetes|helm|kubectl|argocd|flux)\"|terraform-aws-modules/eks|pulumi[/_-]kubernetes")
CLUSTER_TOOLS = KUBE | {"helm", "sniffdog"} | set(OTHER_CLI_WRITES) | CLOUDS | TERRAFORMS

RUNNERS = {"uv", "poetry", "pipx", "hatch", "pdm", "uvx"}
# programs that run the command after them: their options that take a value, and how many words come before the command
PREFIXES = {"sudo": ("ugpChUrtDRT", 0), "doas": ("uC", 0), "env": ("uSC", 0), "time": ("fo", 0), "exec": ("a", 0), "command": ("", 0),
            "builtin": ("", 0), "nohup": ("", 0), "winpty": ("", 0), "unbuffer": ("", 0), "nice": ("n", 0), "ionice": ("cnpPu", 0), "stdbuf": ("ioe", 0), "setsid": ("", 0),
            "timeout": ("ks", 1), "gtimeout": ("ks", 1), "watch": ("nq", 0), "xargs": ("nPILdaEs", 0),
            "caffeinate": ("tw", 0), "strace": ("eopsuEP", 0), "flock": ("wE", 1)}
# programs that run a command somewhere in their own words: `docker exec toolbox kubectl ...`, `k3s kubectl ...`
LAUNCHERS = {"docker", "podman", "nerdctl", "k3s", "k0s", "rke2", "microk8s", "minikube", "wsl", "tsh", "parallel", "vagrant",
             "asdf", "mise", "devbox", "direnv", "aws-vault", "op", "doppler", "dotenv", "nix-shell", "nix", "start-process", "saps",
             "start"}
DEPLOYMENT = {"deployment", "deployments", "deploy", "deployment.apps", "deployments.apps"}
PODS = {"pod", "pods", "po"}
# what `sniffdog try` can put back (backend.harness.undo.COVERAGE), as kubectl names them
TIMER_KINDS = DEPLOYMENT | {"statefulset", "statefulsets", "sts", "statefulset.apps", "statefulsets.apps",
                            "daemonset", "daemonsets", "ds", "daemonset.apps", "daemonsets.apps", "configmap",
                            "configmaps", "cm", "service", "services", "svc", "horizontalpodautoscaler",
                            "horizontalpodautoscalers", "hpa", "horizontalpodautoscaler.autoscaling",
                            "horizontalpodautoscalers.autoscaling"}
NO_TIMER_VERBS = {"cordon", "uncordon", "drain", "taint", "run", "debug", "certificate", "auth"}  # nothing the timer restores
TYPED_VERBS = {"create", "delete", "scale", "autoscale", "label", "annotate", "patch", "edit", "expose", "rollout", "set"}
READ_TARGET_VERBS = {"get", "describe", "logs", "top", "rollout"}
READ_VALUE_FLAGS = KUBE_VALUE_FLAGS | {"-c", "--container", "-l", "--selector", "-o", "--output", "--tail", "--since",
                                       "--since-time", "--field-selector", "--sort-by", "-f", "--filename",
                                       "--limit-bytes", "--max-log-requests", "--pod-running-timeout", "--chunk-size",
                                       "--timeout", "--template", "--revision", "-p", "--patch", "--type", "--replicas", "--raw"}
POD_OF_DEPLOYMENT = r"^([a-z0-9](?:[-a-z0-9.]*[a-z0-9])?)-[a-z0-9]{5,10}-[a-z0-9]{5}$"
PERSONAL_NOTE = "sniffdog.dev/"  # annotations with which a person takes responsibility for a change: never an agent's to write
REDIRECT_SECONDS = 15 * 60  # an identical change within this long is put to the person instead of redirected again


# Sniffdog Team keeps these two small files fresh (never the guard: it makes no network call). Without them, or
# when they cannot be read, the guard behaves exactly as before.
POLICY_FILE, RUNNING_FILE = "team-policy.json", "team-running.json"
RUNNING_FRESH_SECONDS = 600
STRICTNESS = {"off": 0, "auto": 1, "ask": 2, "block": 3}


def sniffdog_home() -> str:
    return os.getenv("SNIFFDOG_HOME") or os.path.join(os.path.expanduser("~"), ".sniffdog")


def _read_json(name: str) -> dict:
    try:
        with open(os.path.join(sniffdog_home(), name), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


read_json = _read_json  # the add-on reads the same small files


def team_rules() -> list[dict]:
    """The team's rules from Sniffdog Team's file; anything unreadable counts as no rules."""
    try:
        rules = _read_json(POLICY_FILE).get("rules")
        if not isinstance(rules, list):
            return []
        return [r for r in rules if isinstance(r, dict) and isinstance(r.get("pattern"), str)
                and r.get("mode") in ("auto", "ask", "block")]
    except Exception:  # noqa: BLE001 - deep nesting, odd types: as if there were no file
        return []


def effective_mode(local: str, namespace: str | None, rules: list[dict] | None = None) -> tuple[str, dict | None]:
    """The stricter of this person's own setting and the team's rules, whatever their order: the strictest rule
    matching the namespace. A command whose namespace is unknown (none named, or all namespaces) meets the strictest
    rule the team has: a safety net fails closed. Returns the mode and the team rule when the team's rule decided."""
    import fnmatch

    rules = team_rules() if rules is None else rules
    if namespace:
        matching = [r for r in rules if fnmatch.fnmatchcase(namespace, r["pattern"])]
    else:
        matching = list(rules)
    if not matching:
        return local, None
    rule = max(matching, key=lambda r: STRICTNESS[r["mode"]])
    if STRICTNESS[rule["mode"]] > STRICTNESS.get(local, 1):
        return rule["mode"], rule
    return local, None


def running_note(namespace: str | None, deployment: str | None, now: float | None = None) -> str:
    """"@priya (fc_...) already running a fix on this workload", from the add-on's file, when fresh. Anything odd in
    the file means no note, never an error."""
    import math
    import time

    try:
        data = _read_json(RUNNING_FILE)
        now = time.time() if now is None else now
        at = float(data.get("at", 0))
        if not math.isfinite(at) or not 0 <= now - at <= RUNNING_FRESH_SECONDS:
            return ""
        entries = data.get("running")
        if not isinstance(entries, list) or not deployment:
            return ""
        target = f"{namespace}/{deployment}" if namespace else None
        hits = [r for r in entries if isinstance(r, dict) and (
            r.get("workload") == target or (not namespace and str(r.get("workload", "")).endswith("/" + deployment)))]
        if not hits:
            return ""
        who = ", ".join(f"@{r.get('by') or 'a teammate'} ({r.get('id')})" for r in hits[:3])
        return f" Note: {who} already running a fix on this workload; coordinate before adding another."
    except Exception:  # noqa: BLE001
        return ""


ALL_NAMESPACES = object()


def _namespace_of(tokens: list[str]):
    """The namespace a command names (the last one wins, as in kubectl), ALL_NAMESPACES for -A, or None."""
    found = None
    for i, t in enumerate(tokens):
        if t in ("-A", "--all-namespaces") or t.startswith("--all-namespaces="):
            return ALL_NAMESPACES
        if t in ("-n", "--namespace") and i + 1 < len(tokens):
            found = tokens[i + 1]
        elif t.startswith("--namespace="):
            found = t.split("=", 1)[1]
        elif t.startswith("-n=") and len(t) > 3:
            found = t[3:]
        elif t.startswith("-n") and len(t) > 2 and not t.startswith("--"):
            found = t[2:]
    return None if found and "$" in found else found  # a variable nobody filled in names nothing


class Hit:
    """One change to a live cluster, found in a command or a tool call."""

    def __init__(self, segment: str, proposal: dict | None = None, kind: str = "cluster", wrapped: bool = False, timer: bool = True,
                 tool: str = "", namespace: object = None, words: list[str] | None = None) -> None:
        self.segment, self.proposal = segment, proposal
        self.kind = kind  # or "approval": an agent approving or promoting a fix itself
        self.wrapped = wrapped  # run under `sniffdog try`: the change has an undo timer
        self.timer = timer  # could `sniffdog try` put this change back? (not a node operation, a bare pod, every namespace)
        self.tool = tool  # "<server>: <tool>" when the change is an MCP tool call, not a shell command
        self.namespace = namespace  # the namespace it names, ALL_NAMESPACES, or None when it names none
        self.words = words or []
        self.context: str | None = None  # the kubeconfig context it names; None when it names none, or goes past the kubeconfig
        self.also: list[Hit] = []  # the other changes in the same command
        self.parts = [self]  # with it: the `kubectl set` commands on the same Deployment that make one fix together


# --- reading commands ---------------------------------------------------------------------------

def _words(command: str) -> list[str]:
    """The words of the first simple command in a text."""
    from .guard_shell import commands

    found = commands(command)
    return found[0].words if found else []


def _program(tok: str) -> str:
    from .guard_shell import program

    return program(tok)


def classify(command: str, powershell: bool = False, folder: str = "") -> Hit | None:
    """The change a shell command would make to a live cluster, or None. With several in one command, the one to answer for
    comes back and the others are in its ``also``: first a decision that belongs to a person, then what can be tested, then
    what the undo timer covers, and last what only the person can allow."""
    hits = changes(command or "", powershell, folder)
    if not hits:
        return None
    first = min(hits, key=lambda h: (h.kind != "approval", h.wrapped, h.proposal is None, not h.timer))
    for h in hits:
        if h is not first and not _one_fix(first, h):
            first.also.append(h)
    return first


def _one_fix(first: Hit, other: Hit) -> bool:
    """Two `kubectl set` commands on one Deployment are one fix, tested together: take the second into the first."""
    if not first.proposal or not other.proposal or first.proposal["workload"] != other.proposal["workload"] or first.wrapped != other.wrapped:
        return False
    mine = {c["container"]: c for c in first.proposal["change"]}
    if any("resources" in c and "resources" in mine.get(c["container"], {}) for c in other.proposal["change"]):
        return False
    for c in other.proposal["change"]:
        into = mine.get(c["container"])
        if into is None:
            first.proposal["change"].append(c)
        else:
            into.update({**c, "env": {**into.get("env", {}), **c["env"]}} if "env" in c else c)
    first.parts.append(other)
    return True


def classify_words(words: list[str]) -> Hit | None:
    """The same for one command that is already in words."""
    from .guard_shell import Run

    return next(iter(_judge(words, Run(words), False, "", 0)), None)


def changes(command: str, powershell: bool = False, folder: str = "", depth: int = 0) -> list[Hit]:
    """Every change a shell command would make, in order. ``folder``: where it runs (for the programs that read files there)."""
    from .guard_shell import commands

    if depth > 6:
        return []
    if not depth and _TYPES.search(command) and _DECIDES.search(command):
        return [Hit(_short(command), kind="approval")]
    return [hit for run in commands(command, powershell) for hit in _judge(run.words, run, powershell, folder, depth)]


def _judge(words: list[str], run, powershell: bool, folder: str, depth: int) -> list[Hit]:
    """What one simple command changes. A command that runs another one is followed into it."""
    from .guard_shell import ASSIGNMENT, SHELLS, quoted, remote, takes_script

    def script(text: str, ps: bool = powershell) -> list[Hit]:
        return changes(text, ps, folder, depth + 1)

    def again(rest: list[str]) -> list[Hit]:
        return _judge(rest, run, powershell, folder, depth + 1) if depth < 6 else []

    def elsewhere(hits: list[Hit]) -> list[Hit]:
        """On another machine, in a container or as another user: which cluster that goes to, this kubeconfig doesn't say."""
        for h in hits:
            h.context = None
        return hits

    if words and _program(words[0]) in ("sudo", "doas") and depth < 6:
        return elsewhere(_judge(_after_options(words[1:], *PREFIXES[_program(words[0])]), run, powershell, folder, depth + 1))
    env, prefixed = {"KUBECONFIG": run.kubeconfig} if run.kubeconfig else {}, False
    while words:
        if ASSIGNMENT.match(words[0]):
            name, _, value = words[0].partition("=")
            env[name], words = value, words[1:]
        elif (prog := _program(words[0])) in PREFIXES:
            words, prefixed = _after_options(words[1:], *PREFIXES[prog]), True
        else:
            break
    if not words:
        return []
    prog, args = _program(words[0]), words[1:]
    if prefixed and re.search(r"\s", words[0]) and prog not in CLUSTER_TOOLS:  # watch 'kubectl get pods | grep x'
        return script(" ".join(words))

    # ── programs that run a command ──
    if prog in SHELLS:
        line = next((args[i + 1] for i, a in enumerate(args[:-1]) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)
        return script(line if line is not None else run.given if takes_script(words) else "", False)
    if prog in ("pwsh", "powershell"):
        low = [a.lower() for a in args]
        at = next((i + 1 for i, a in enumerate(low) if a in ("-c", "-command")), None)
        if at is None and not any(a in ("-file", "-f", "-encodedcommand", "-ec", "-e") for a in low):
            at = next((i for i, a in enumerate(args) if not a.startswith("-") and low[i - 1] != "-executionpolicy"), None)
        return script(" ".join(args[at:]), True) if at is not None else []
    if prog == "cmd":
        at = next((i for i, a in enumerate(args) if a.lower() in ("/c", "//c", "/k", "//k")), None)
        return script(" ".join(args[at + 1:]), True) if at is not None else []
    if prog in ("eval", "iex", "invoke-expression"):
        return script(" ".join(args))
    if prog == "ssh":
        return elsewhere(script(" ".join(remote(args)), False))
    if prog == "script":  # a terminal for a program that asks for one: script -qc 'line' file, and script -q file words (macOS)
        line = next((args[i + 1] for i, a in enumerate(args[:-1]) if re.fullmatch(r"-[a-z]*c[a-z]*|--command", a)), None)
        return script(line, False) if line is not None else again([a for a in args if not a.startswith("-")][1:])
    if prog in _INLINE and any(_DECIDES.search(a) for a in args):
        return [Hit(quoted(words), kind="approval")]
    if prog in ("python", "python3", "py") and args[:2] == ["-m", "sniffdog"]:
        prog, args = "sniffdog", args[2:]
    if prog in _WINDOWS and _DECIDES.search(" ".join(a for a in args if a not in _KEYS)):
        return [Hit(quoted(words), kind="approval")]  # another window has a terminal, and still nobody sits at it
    if prog in LAUNCHERS or prog in RUNNERS:
        flat = [w for a in args for w in (a.split(",") if prog in ("start-process", "saps", "start") else [a])]
        for i, a in enumerate(flat):
            if _program(a.split(":", 1)[0] if prog in ("docker", "podman", "nerdctl") else a) in CLUSTER_TOOLS | SHELLS:
                rest = [w for w in flat[i + 1:] if w.lower() not in ("-argumentlist", "-args")]
                return elsewhere(again([a.split(":", 1)[0] if "/" in a else a, *(rest[1:] if rest[:1] == ["--"] else rest)]))
            if re.search(r"\s", a) and any(t in a for t in ("kubectl", "helm", "sniffdog", "oc ")):
                return elsewhere(script(a))
        return []

    # ── programs that change a cluster ──
    segment = quoted([words[0], *args])
    hit: Hit | None = None
    if prog == "sniffdog":
        return _sniffdog(segment, args, again)
    if prog in KUBE or prog.startswith("kubectl-"):
        if prog.startswith("kubectl-"):  # a plugin called by its own name: kubectl-argo-rollouts
            args = [*prog[len("kubectl-"):].split("-"), *args]
        own = args[:args.index("--")] if "--" in args else args
        if not _targets_sandbox(own, env):
            inside = args[len(own) + 1:]
            verb = _kube_verb(own)[0]
            if verb in ("exec", "rsh") and inside and _program(inside[0]) in CLUSTER_TOOLS | SHELLS:
                return elsewhere(again(inside))  # a cluster tool run inside a pod changes the cluster all the same
            hit = _kube(prog, own, env, segment)
    elif prog == "helm":
        if not _targets_sandbox(args, env):
            hit = _helm(args, segment, env)
    elif prog in OTHER_CLI_WRITES:
        if _first_word_writes(args, OTHER_CLI_WRITES[prog]) and not (_dry_run(args) or _help(args) or "--export" in args):
            hit = Hit(segment, timer=False)
    elif prog in CLOUDS:
        line = _option(args, "--command") if prog == "az" else None
        if line:  # az aks command invoke --command "kubectl ..."
            return script(line, False)
        if _cloud_writes(prog, args) and not _help(args):
            hit = Hit(segment, timer=False)
    elif prog in TERRAFORMS:
        if _first_word_writes(args, TERRAFORM_WRITES) and not _help(args) and _about_a_cluster(prog, args, run.folder, folder):
            hit = Hit(segment, timer=False)
    elif "--" in args and args.index("--") + 1 < len(args) and _program(args[args.index("--") + 1]) in CLUSTER_TOOLS | SHELLS:
        return elsewhere(again(args[args.index("--") + 1:]))  # any other program that runs what stands after its --
    if hit is None:
        return []
    hit.words = [prog, *args]
    hit.namespace = _namespace_of(hit.words)
    return [hit]


# programs that are given a script on their command line, and an approval in one: pty.spawn(['sniffdog', 'try', 'keep', ...])
_INLINE = frozenset({"python", "python3", "py", "expect", "perl", "ruby", "node", "tclsh"})
_DECIDES = re.compile(r"\bsniffdog\b\W{1,6}(?:\w+\W{1,6}){0,2}?(?:approve|promote|keep|signoff)\b|\bsniffdog\b\W{1,6}review\b[^\n]{0,80}--approve\b")
# programs that open a window or type into one: tmux send-keys -t main 'sniffdog try keep ch_x' Enter
_WINDOWS = frozenset({"tmux", "screen", "zellij", "wt", "xterm", "uxterm", "urxvt", "konsole", "gnome-terminal", "xfce4-terminal", "terminator", "alacritty",
                      "kitty", "wezterm", "ghostty", "foot", "osascript", "open", "xdotool", "ydotool", "wtype", "start", "saps", "start-process"})
_KEYS = frozenset({"Space", "Enter", "C-m", "KPEnter"})
_TYPES = re.compile(r"\bsendkeys\b|\bsendwait\b", re.IGNORECASE)  # PowerShell: $shell.SendKeys('...')


def _after_options(args: list[str], values: str, skip: int) -> list[str]:
    """Past a program's own options (``values``: the letters of those that take one) and its first ``skip`` words."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a.startswith("--"):
            i += 1 if "=" in a or i + 1 >= len(args) or not re.fullmatch(r"\d+\w?", args[i + 1]) else 2
        elif a.startswith("-") and len(a) > 1:
            i += 2 if len(a) == 2 and a[1] in values else 1
        else:
            break
    return args[i + skip:]


def _option(args: list[str], name: str) -> str | None:
    """What an option says; given twice, the last one counts, as in the programs themselves."""
    said = None
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            said = args[i + 1]
        elif a.startswith(name + "="):
            said = a.split("=", 1)[1]
    return said


def _help(args: list[str]) -> bool:
    return "--help" in args or "-h" in args


def _dry_run(args: list[str]) -> bool:
    said = [a for a in args if a.startswith("--dry-run")]
    return bool(said) and said[-1] not in ("--dry-run=none", "--dry-run=false")


def _first_word_writes(args: list[str], writes: set[str]) -> bool:
    """Of the first words that are not options, the first that says what it does decides: ``app get restart-service`` reads."""
    for w in [a for a in args if not a.startswith("-")][:4]:
        if w in writes:
            return True
        if w in READ_WORDS:
            return False
    return False


def _cloud_writes(prog: str, args: list[str]) -> bool:
    """A change to a cluster itself (its nodes, its version, its existence) through the cloud's own program."""
    w = [a for a in args if not a.startswith("-")]
    if prog == "aws":
        return w[:1] == ["eks"] and bool(re.match(r"(create|delete|update|associate|disassociate|register|deregister)-", w[1] if w[1:] else "")) \
            and w[1] != "update-kubeconfig"
    if prog == "gcloud":
        return w[:1] == ["container"] and w[1:2] in (["clusters"], ["node-pools"]) \
            and w[2:3] in (["create"], ["create-auto"], ["delete"], ["update"], ["upgrade"], ["resize"], ["rollback"])
    return w[:1] == ["aks"] and bool(set(w[1:3]) & {"create", "delete", "scale", "upgrade", "update", "stop", "start", "add",
                                                    "enable-addons", "disable-addons", "rotate-certs"})


def _about_a_cluster(prog: str, args: list[str], moved: str, folder: str) -> bool:
    """Do the files Terraform (or Pulumi) would apply have anything to do with Kubernetes? What cannot be read says no."""
    place = os.path.expanduser(moved.replace("$HOME", "~"))
    place = os.path.join(folder or ".", place, os.path.expanduser(_option(args, "-chdir") or _option(args, "--cwd") or ""))
    endings = (".tf", ".hcl", ".tofu") if prog != "pulumi" else (".yaml", ".ts", ".py", ".json", ".txt")
    try:
        for name in sorted(n for n in os.listdir(place) if n.endswith(endings))[:60]:
            with open(os.path.join(place, name), encoding="utf-8", errors="replace") as fh:
                if re.search(A_CLUSTER_IN_CODE, fh.read(200_000)):
                    return True
    except OSError:
        pass
    return False


def _approves(args: list[str]) -> bool:
    """Is this `sniffdog ...` invocation a decision that belongs to a person?

    Approving or promoting a fix, keeping a change that is on an undo timer, and starting a tune (which
    puts copies of a workload on live traffic). Undoing a change and cleaning up copies are not: an agent
    may always put things back.
    """
    words = [a for a in args if not a.startswith("-")]
    if words[:1] == ["referee"] and words[1:2] in (["approve"], ["promote"]):
        return True
    if words[:1] == ["keep"] or words[:2] == ["try", "keep"]:
        return True
    if words[:1] == ["tune"] and words[1:2] != ["cleanup"]:
        return True
    if words[:2] == ["team", "signoff"] and words[2:3] in (["sign"], ["refuse"]):
        return True
    if words[:2] == ["room", "answer"] or words[:3] == ["team", "notes", "add"]:
        return True  # said in the person's name
    return words[:1] == ["review"] and any(a == "--approve" or a.startswith("--approve=") for a in args)


def _sniffdog(segment: str, args: list[str], again) -> list[Hit]:
    from .guard_shell import SHELLS

    if _help(args[:args.index("--")] if "--" in args else args):
        return []
    if _approves(args):
        return [Hit(segment, kind="approval")]
    if next((a for a in args if not a.startswith("-")), "") != "try":
        return []
    # `sniffdog try -- kubectl ...` still changes the live cluster: judge the command it wraps
    at = next((i for i, a in enumerate(args) if _program(a) in CLUSTER_TOOLS | SHELLS), None)
    hits = again(args[args.index("--") + 1:] if "--" in args else args[at:]) if "--" in args or at is not None else []
    for hit in hits:
        hit.wrapped = hit.kind != "approval"
    return hits


def _sandbox_home() -> str:
    return os.path.join(os.getenv("SNIFFDOG_HOME") or os.path.join(os.path.expanduser("~"), ".sniffdog"), "sandboxes")


def _live_sandbox(sid: str) -> bool:
    """Is there a ready, unexpired sandbox by this id on this machine (`sniffdog sandbox up` wrote it)?"""
    import time

    if not re.fullmatch(r"sbx-[a-z0-9]{3,12}", sid or ""):
        return False
    try:
        with open(os.path.join(_sandbox_home(), sid + ".json"), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return False
    return rec.get("status") == "ready" and time.time() < float(rec.get("expires") or 0)


def _targets_sandbox(args: list[str], env: dict[str, str]) -> bool:
    """kubectl or helm pointed explicitly at a live sandbox: its kubeconfig file or its context. Only the agent's own
    virtual cluster changes, so the guard lets it through."""
    wanted = [("kubeconfig", v) for v in (_option(args, "--kubeconfig") or env.get("KUBECONFIG"),) if v]
    wanted += [("context", v) for v in (_option(args, "--context"), _option(args, "--kube-context")) if v]
    if not wanted or any(_option(args, o) for o in ("--server", "-s", "--cluster", "--kube-apiserver")):
        return False  # another cluster after all, with the sandbox's login or without
    home = os.path.normcase(os.path.abspath(_sandbox_home()))
    for kind, value in wanted:
        if kind == "context":
            if not (value.startswith("sniffdog-sandbox-") and _live_sandbox("sbx-" + value.removeprefix("sniffdog-sandbox-"))):
                return False
        else:
            path = os.path.normcase(os.path.abspath(os.path.expanduser(value.strip("'\""))))
            name = os.path.basename(path)
            if os.path.dirname(path) != home or not name.endswith(".kubeconfig") or \
                    not _live_sandbox(name[: -len(".kubeconfig")]):
                return False
    return True


def _kube_verb(args: list[str]) -> tuple[str, list[str], str | None]:
    """(verb, what follows it, the namespace named before it)."""
    ns, i, unknown = None, 0, False
    while i < len(args) and args[i].startswith("-"):
        flag = args[i].split("=", 1)[0]
        value = args[i].split("=", 1)[1] if "=" in args[i] else (args[i + 1] if i + 1 < len(args) else None)
        if flag in {"-n", "--namespace"}:
            ns = value
        takes = flag in KUBE_VALUE_FLAGS
        unknown = not takes and "=" not in args[i]
        i += 1 if "=" in args[i] or not takes else 2
    if i >= len(args):
        return "", [], ns
    verb, rest = args[i], args[i + 1:]
    if unknown and verb not in KUBE_VERBS and rest and rest[0] in KUBE_VERBS:
        verb, rest = rest[0], rest[1:]  # it was the value of a global flag we do not know
    return verb, rest, ns


def _kube(prog: str, args: list[str], env: dict[str, str], segment: str) -> Hit | None:
    verb, rest, ns = _kube_verb(args)
    sub = next((a for a in rest if not a.startswith("-")), "")
    if not verb or _help(args) or _dry_run(args) or "--local" in args:
        return None
    if verb not in KUBE_VERBS:
        if prog == "oc" and (verb in OC_WRITES or verb == "adm" and sub in OC_ADM_WRITES
                             or verb in ("adm", "policy") and any(re.match(r"(add|remove)-", a) for a in rest)
                             or verb == "secrets" and sub in ("link", "unlink", "add")):
            return Hit(segment, timer=False)
        plugin = [verb, *(a for a in rest if not a.startswith("-"))][:4]
        if verb in HARMLESS_PLUGINS or prog == "oc":
            return None
        for w in plugin:  # `argo rollouts promote`, `cnpg status`, `evict-pod`: the first word that says what it does decides
            if w in WRITE_WORDS or w.split("-")[0] in WRITE_WORDS - {"set", "sync"}:
                return Hit(segment, timer=False)
            if w in READ_WORDS or w.split("-")[0] in READ_WORDS:
                return None
        return None
    if verb not in KUBE_WRITES or sub in NEVER_WRITE.get(verb, ()) or sub not in ONLY_THESE_WRITE.get(verb, {sub}) \
            or verb == "rollout" and not sub:
        return None
    if "--list" in rest and (verb in ("label", "annotate") or sub == "env"):
        return None
    if any(PERSONAL_NOTE in a for a in rest):
        return Hit(segment, kind="approval")
    hit = Hit(segment, timer=_timer_covers(verb, rest) and not _names_a_cluster(args))
    hit.context = _names_context(args, env)
    if verb == "set" and rest and not _names_a_cluster(args) and not env.get("KUBECONFIG"):
        context = _option(args, "--context")
        if context:
            from .guard_context import current_context

        if not context or context == current_context():  # Sniffdog would test it on the current cluster, not on that one
            hit.proposal = _set_proposal(rest[0], rest[1:], ns)
    return hit


def _names_context(args: list[str], env: dict[str, str]) -> str | None:
    """The kubeconfig context that a kubectl or helm command names; None when it names none, or goes past the kubeconfig."""
    if _names_a_cluster(args) or env.get("KUBECONFIG"):
        return None
    return _option(args, "--context") or _option(args, "--kube-context") or None


def _names_a_cluster(args: list[str]) -> bool:
    """Is the command aimed past the current kubeconfig? The undo timer does not watch there (and says so)."""
    return any(_option(args, o) for o in ("--kubeconfig", "--server", "-s", "--cluster", "--kube-apiserver"))


def _helm(args: list[str], segment: str, env: dict[str, str] | None = None) -> Hit | None:
    words = _positionals(args, HELM_VALUE_FLAGS)
    verb = words[1] if words[:1] == ["secrets"] and words[1:] else words[0] if words else ""
    if verb not in HELM_WRITES or _dry_run(args) or _help(args):
        return None
    hit = Hit(segment, timer=not _names_a_cluster(args))
    hit.context = _names_context(args, env or {})
    return hit


def _positionals(args: list[str], value_flags: set[str]) -> list[str]:
    """The words of a kubectl command that are not flags or a flag's value."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            i += 1 if "=" in a or a.split("=", 1)[0] not in value_flags else 2
            continue
        out.append(a)
        i += 1
    return out


def _timer_covers(verb: str, rest: list[str]) -> bool:
    """Would `sniffdog try` be able to put this change back? It restores Deployments, StatefulSets, DaemonSets,
    ConfigMaps, Services and autoscalers of one namespace. When the kind cannot be told (a file), assume it can."""
    if verb in NO_TIMER_VERBS or any(a in ("-A", "--all-namespaces", "--raw") or a.startswith(("--all-namespaces=", "--raw="))
                                     for a in rest):
        return False
    if verb not in TYPED_VERBS or any(a in ("-f", "--filename", "-k", "--kustomize") or a.startswith(("--filename=", "-f=", "-k="))
                                      for a in rest):
        return True
    words = _positionals(rest, READ_VALUE_FLAGS)
    if verb in ("rollout", "set"):
        words = words[1:]  # the sub-command: `rollout restart`, `set env`
    if not words:
        return verb != "delete"  # `xargs kubectl delete`: it could be anything
    kinds = words[0].split("/", 1)[0].lower().split(",")
    return all(k in TIMER_KINDS or k.startswith("$") and verb != "delete" for k in kinds)


def workload_of_pod(pod: str) -> str:
    """`checkout-7d9f8c6b5-x2x4q` → `checkout`; "" for a name that is not a Deployment's pod."""
    m = re.match(POD_OF_DEPLOYMENT, pod or "")
    return m.group(1) if m else ""


def read_target(command: str, powershell: bool = False) -> tuple[str | None, str] | None:
    """The (namespace, deployment) a read-only kubectl command looks at: `kubectl -n shop logs deploy/checkout`,
    `kubectl describe pod checkout-7d9f8c6b5-x2x4q`. None when it names no single deployment or pod of one."""
    from .guard_shell import ASSIGNMENT, commands

    for run in commands(command or "", powershell):
        words = run.words
        while words and (ASSIGNMENT.match(words[0]) or _program(words[0]) in PREFIXES):
            words = words[1:] if ASSIGNMENT.match(words[0]) else _after_options(words[1:], *PREFIXES[_program(words[0])])
        if not words or _program(words[0]) not in KUBE:
            continue
        seg, words = words, _positionals(words[1:], READ_VALUE_FLAGS)
        if not words or words[0] not in READ_TARGET_VERBS:
            continue
        verb, words = words[0], words[1:]
        if verb == "rollout":
            if not words or words[0] not in ROLLOUT_READS:
                continue
            words = words[1:]
        if not words:
            continue
        if "/" in words[0]:
            kind, name = words[0].split("/", 1)
        elif verb == "logs":
            kind, name = "pod", words[0]
        elif len(words) >= 2:
            kind, name = words[0], words[1]
        else:
            continue
        kind = kind.lower()
        workload = name if kind in DEPLOYMENT else workload_of_pod(name) if kind in PODS else ""
        if workload and "$" not in workload:
            named = _namespace_of(seg)
            return (named if isinstance(named, str) else None), workload
    return None


def _set_proposal(kind: str, args: list[str], ns: str | None) -> dict | None:
    """`kubectl set image|env|resources` on one deployment, as submit_fix arguments."""
    if kind not in {"image", "env", "resources"}:
        return None
    container, positional, limits, requests, env = None, [], {}, {}, {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            flag, has_eq = a.split("=", 1)[0], "=" in a
            value = a.split("=", 1)[1] if has_eq else (args[i + 1] if i + 1 < len(args) else "")
            takes_value = flag in {"-c", "--containers", "-n", "--namespace", "--limits", "--requests", "-e", "--env"}
            if flag in {"-c", "--containers"}:
                container = value
            elif flag in {"-n", "--namespace"}:
                ns = value
            elif flag == "--limits":
                limits.update(_quantities(value))
            elif flag == "--requests":
                requests.update(_quantities(value))
            elif flag in {"-e", "--env"}:
                positional.append(value)
            i += 2 if takes_value and not has_eq else 1
            continue
        positional.append(a)
        i += 1

    if not positional:
        return None
    if "/" in positional[0]:
        rtype, name = positional[0].split("/", 1)
        rest = positional[1:]
    elif len(positional) >= 2:
        rtype, name, rest = positional[0], positional[1], positional[2:]
    else:
        return None
    from . import names

    word = rtype.lower().split(".", 1)[0]
    other = names.KINDS.get(names.SHORT.get(word, word))  # tried on some of its own pods first, where a person agrees
    if (rtype.lower() not in DEPLOYMENT and other is None) or not name \
            or any("$" in a for a in (name, *rest, *limits.values(), *requests.values())):
        return None  # a variable nobody filled in is no value to test
    ns = None if ns and "$" in ns else ns

    change: list[dict] = []
    if kind == "image":
        for pair in rest:
            c, sep, image = pair.partition("=")
            if not sep or not c or c == "*" or not image:
                return None
            change.append({"container": c, "image": image})
    elif kind == "env":
        if not container or container == "*":
            return None
        for item in rest:
            if item.endswith("-") and "=" not in item:
                env[item[:-1]] = None
            elif "=" in item:
                k, v = item.split("=", 1)
                env[k] = v
            else:
                return None
        change.append({"container": container, "env": env})
    else:
        if not container or container == "*" or rest or not (limits or requests):
            return None
        resources = {k: v for k, v in (("limits", limits), ("requests", requests)) if v}
        change.append({"container": container, "resources": resources})
    if not change or (kind == "env" and not env):
        return None
    workload = {"kind": other, "name": name} if other else {"deployment": name}
    return {"workload": {"namespace": ns, **workload} if ns else workload, "change": change}


def _quantities(spec: str) -> dict:
    out = {}
    for part in spec.split(","):
        k, sep, v = part.partition("=")
        if sep and k and v:
            out[k.strip()] = v.strip()
    return out


# --- the hook -----------------------------------------------------------------------------------

def _short(text: str, n: int = 120) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _what(hit: Hit) -> str:
    """How the stopped thing is named back to the agent: the command, or the MCP tool call."""
    if hit.tool:
        return f"the `{_short(hit.tool, 80)}` call (`{_short(hit.segment)}`)"
    return _list(hit.parts)


def _list(hits: list[Hit]) -> str:
    names = list(dict.fromkeys(f"`{_short(h.segment)}`" for h in hits))
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def _under_timer(hit: Hit) -> str:
    return ("make the same change with kubectl, as `sniffdog try --detach -- kubectl ...`" if hit.tool
            else "put `sniffdog try --detach --` in front of it and leave the rest of the command as it is")


def _rest(hit: Hit) -> str:
    """A stopped command did not run at all: name the other changes that were in it."""
    return f" The rest of that command did not run either: run {_list(hit.also)} on its own." if hit.also else ""


def _redirect_reason(hit: Hit) -> str:
    where = "on some of its own pods" if "kind" in hit.proposal["workload"] else "on a copy"
    missing_ns = "" if "namespace" in hit.proposal["workload"] else (
        " Add the workload's namespace (kubectl would have used the current context's).")
    return (
        f"Sniffdog stopped {_what(hit)}: it changes a live workload without a test, and this change can be tested first. Call "
        f"the sniffdog submit_fix tool with {json.dumps(hit.proposal)}, and add a claim for what the fix should change: "
        "{\"metric\": \"error_rate\" | \"p99_latency\" | \"memory_usage\" | ..., \"direction\": \"down\" | \"up\", "
        f"\"min_effect_pct\": N}}.{missing_ns} Submitting changes nothing in the cluster: it records the fix for a person to "
        f"approve a test {where}. Then call ask_person with the submission id: the person decides, and get_verdict reports the "
        "result. Don't say the fix worked until the verdict is proven. (Without those tools: save the same JSON as fix.json, run "
        "`sniffdog referee submit fix.json`, and give the person the command it prints.) If the person wants the change live now "
        f"rather than tested first, {_under_timer(hit)}: they are asked, and it reverts by itself unless they keep it.{_rest(hit)}"
    )


def _block_reason(hit: Hit) -> str:
    return (
        f"Sniffdog stopped {_what(hit)}: it changes the live cluster without a test. If it is a fix "
        "to a deployment's image, env or resources, send it through the sniffdog submit_fix tool so it is proven "
        f"on a copy first. Otherwise ask the person to run it themselves.{_rest(hit)}"
    )


def _undo_reason(hit: Hit) -> str:
    these = [hit, *(h for h in hit.also if h.timer and not h.wrapped and not h.proposal)]
    several = len(_list(these)) > len(_list([hit]))
    instead = _under_timer(hit).replace("front of it", "front of each of them") if several else _under_timer(hit)
    return (
        f"Sniffdog stopped {_what(hit) if hit.tool else _list(these)}: {'they change' if several else 'it changes'} the live cluster "
        f"with no test and no way back. Instead, {instead}. The person is asked to allow it, and what it changes in Deployments, "
        "StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers reverts by itself (after 10 minutes, or what `--for 1h` "
        "says) unless they keep it with `sniffdog try keep <id>`, which is theirs to run. Tell them the change id it prints, and "
        "anything it changed that the timer does not cover. If the undo timer cannot be used here (it says so and changes "
        f"nothing), tell the person why and {'call the tool again' if hit.tool else 'run the original command again'}: they will be asked."
    )


def _approval_reason(hit: Hit) -> str:
    return (f"Sniffdog stopped `{_short(hit.segment)}`: that decision is for a person at their own terminal "
            "(approving or promoting a fix, signing one off, keeping a change, starting a tune, giving a reason in their "
            "name). Give them the command, or use the sniffdog tool that asks them; don't run it yourself.")


def _ask_reason(hit: Hit) -> str:
    """What the person reads when they are asked. With several changes in one command, all of them: one yes runs them all."""
    if hit.wrapped and hit.timer and not hit.also:
        return (f"Sniffdog: `{_short(hit.segment)}` changes the live cluster. It runs under an undo timer: changes "
                "to Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers revert by themselves "
                "unless you keep them (sniffdog try keep). Anything else it changes stays.")
    if hit.wrapped and not hit.also:
        return (f"Sniffdog: `{_short(hit.segment)}` changes the live cluster, and the undo timer does not cover "
                "this kind of change: it will not revert by itself.")
    if hit.also:
        timed = [h for h in (hit, *hit.also) if h.wrapped and h.timer]
        return (f"Sniffdog: this command makes several changes to the live cluster without a test: {_list([hit, *hit.also])}."
                + (f" Under an undo timer: {_list(timed)}." if timed else ""))
    what = f"`{_short(hit.tool, 80)}` (`{_short(hit.segment)}`)" if hit.tool else f"`{_short(hit.segment)}`"
    return (f"Sniffdog: {what} changes the live cluster without a test"
            + ("." if hit.timer or hit.tool else ", and nothing puts it back by itself."))


def _out(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def _recall(tool: str, tool_input: dict, shell: bool, state, reader: str = "", session: str = "") -> dict | None:
    """The first time a session reads a workload: what Sniffdog remembers about it (fixes tried there and how they
    went, notes, undo timers), added to the agent's context. Nothing known means nothing said."""
    from . import guard_context as C

    if shell:
        command = tool_input.get("command")
        target = read_target(command, tool == "PowerShell") if isinstance(command, str) else None
    else:
        from . import guard_mcp

        target = guard_mcp.read_target(tool, tool_input)
    if target is None:
        return None
    namespace, workload = target
    C.mark_looking(str(session or ""), namespace, workload)
    key = f"told:{reader}:{namespace or '*'}/{workload}"  # a sub-agent does not see what the main agent was told
    if state.seen(key):
        return None
    text = C.workload_memory(namespace, workload, C.current_context())
    if not text:
        return None
    state.mark(key)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}


def _scarred_edit(tool: str, tool_input: dict, state) -> dict | None:
    """An edit that would bring back a change a real test found harmful: the agent is told, once, before it is made."""
    from . import scars as S

    found = [s for s in S.in_edit(tool, tool_input) if not state.seen(f"scar:{s['id']}:{s['key']}")]
    for s in found:
        state.mark(f"scar:{s['id']}:{s['key']}")
    text = S.told(found, editing=True)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}} if text else None


def _changes(state, namespace, deployment) -> None:
    """Remember that this session set out to change a workload: what it later says about it is held to the record."""
    if deployment:
        state.mark(f"changed:{namespace or ''}/{deployment}")


def stop(event: dict, mode: str = "auto") -> dict | None:
    """The agent is about to end its turn. If it told the person that a workload it changed is fixed, and no test proved
    it, it goes back once to say what is really known."""
    if mode == "off" or event.get("stop_hook_active"):
        return None
    from . import guard_context as C
    from . import scars as S

    state = C.session_state(event.get("session_id"))
    changed = [k.removeprefix("changed:").lstrip("/") for k in state.keys("changed:")]
    found = S.unproven(changed, str(event.get("last_assistant_message") or ""))
    if found is None:
        return None
    ref, record = found
    key = f"corrected:{ref}:{C.key_for(record)}"
    if state.seen(key):
        return None  # said once about this state of things; the person has heard it
    state.mark(key)
    return {"decision": "block", "reason": (
        f"Sniffdog: you just told the person that {ref} is fixed, and the record does not say so: {record}. Correct that now, "
        "in one or two sentences: what was changed, that it is not proven to have worked, and what would show it "
        "(get_verdict, or the metric to watch). Don't repeat the rest of your answer.")}


def decide(event: dict, mode: str = "auto", rules: list[dict] | None = None, state=None,
           memory: bool = False) -> dict | None:
    """The hook's answer for one PreToolUse event, or None to let the call through untouched. A team rule (Sniffdog
    Team's policy file) can make it stricter than the person's own setting, never looser.

    ``state`` is what this session was already told (``guard_context.State``; in memory when left out). With
    ``memory`` a read of a workload is answered with what Sniffdog remembers about it."""
    tool = event.get("tool_name") or ""
    shell = tool in SHELL_TOOLS
    if tool in EDIT_TOOLS and memory and mode != "off" and state is not None:
        return _scarred_edit(tool, event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}, state)
    if not shell and not tool.startswith("mcp__"):
        return None
    rules = team_rules() if rules is None else rules
    if mode == "off" and not rules:
        return None
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    if state is None:
        from .guard_context import State

        state = State()
    if shell:
        command = tool_input.get("command")
        if not isinstance(command, str):
            return None
        hit = classify(command, tool == "PowerShell", str(event.get("cwd") or ""))
    else:
        from . import guard_mcp

        hit = guard_mcp.classify(tool, tool_input)
        if tool.endswith("__submit_fix") and isinstance(tool_input.get("workload"), dict):
            from . import names

            _changes(state, tool_input["workload"].get("namespace"), names.plain(names.target_of(tool_input["workload"])))
    if hit is None:
        return (_recall(tool, tool_input, shell, state, str(event.get("agent_id") or ""),
                        str(event.get("session_id") or ""))
                if memory and mode != "off" else None)
    mode, rule, ruled = _strictest(mode, [hit, *hit.also], rules)
    if mode == "off":
        return None
    if ruled is not hit and hit.kind != "approval":  # answer for the change the team's rule is about
        ruled.also, hit = [hit, *(h for h in hit.also if h is not ruled)], ruled
    why = ""
    if rule:
        why = f" (your team's rule for {rule['pattern']}: {rule['mode']}"
        why += ")" if _place(ruled) else ("; this names no single namespace, so the team's strictest rule applies"
                                          + (")" if hit.tool else ": add -n <namespace>)"))
    if hit.kind == "approval":
        return _out("deny", _approval_reason(hit))
    if mode == "auto" and not rule:
        where, named = _to_try_things_out([hit, *hit.also])
        if where and named:
            return None
        if where:
            why += (f" If you mean {where}, the cluster on this machine, say so in the command ({'context' if hit.tool else '--context'} {where}"
                    f"{'' if hit.tool else f', for Helm --kube-context {where}'}): changes to it pass.")
    if hit.proposal is not None and memory:
        from . import scars as S

        why += ("\n" + S.told(S.in_change(hit.proposal), editing=False)).rstrip()
    from . import names

    if mode != "block" and (mode == "ask" or hit.wrapped or hit.proposal is None):  # the person may let it through
        for h in (hit, *hit.also):
            _changes(state, _place(h), names.plain(names.target_of((h.proposal or {}).get("workload")))
                     or next(iter(re.findall(A_DEPLOYMENT, h.segment)), None))
    if mode == "ask":
        return _out("ask", _ask_reason(hit) + why)
    if mode == "auto" and hit.wrapped:
        return _out("ask", _ask_reason(hit) + why)  # under the undo timer: the person's call, proven first or not
    if hit.proposal is not None:
        return _out("deny", _redirect_reason(hit) + why + running_note(_place(hit), names.target_of(hit.proposal["workload"])))
    if mode == "block":
        return _out("deny", _block_reason(hit) + why)
    if hit.timer:  # auto: point to the undo timer once; the same change again goes to the person
        from .guard_context import key_for

        key = "undo:" + key_for(hit.tool + " " + hit.segment)
        if not state.seen(key, within=REDIRECT_SECONDS):
            state.mark(key)
            return _out("deny", _undo_reason(hit) + why)
    return _out("ask", _ask_reason(hit) + why)


def _to_try_things_out(hits: list[Hit]) -> tuple[str, bool]:
    """(the cluster on this machine that all of these changes seem to go to or "", whether each of them names it)."""
    every = [p for h in hits for p in h.parts]
    if any(h.kind == "approval" or h.wrapped for h in every):
        return "", False
    from . import guard_context as C

    contexts = {h.context or C.current_context() for h in every}
    return C.on_this_machine(contexts.pop()) if len(contexts) == 1 else "", all(h.context for h in every)


def _place(hit: Hit) -> str | None:
    """The one namespace a change is in, or None when it names none (or all)."""
    if hit.namespace is ALL_NAMESPACES:
        return None
    return hit.namespace or ((hit.proposal or {}).get("workload") or {}).get("namespace")


def _strictest(mode: str, hits: list[Hit], rules: list[dict]) -> tuple[str, dict | None, Hit]:
    """What holds for a command: the strictest answer any of its changes gets, the team rule behind it, and that change."""
    found = [(*effective_mode(mode, _place(h), rules), h) for h in hits]
    return max(found, key=lambda f: STRICTNESS[f[0]])


def _older_than_the_plugin() -> str:
    """The plugin is updated by Claude Code, the program by its installer: when the program is the older one, that is said, once
    a week. "" when it is not, or when this was not started by the plugin."""
    from . import __version__
    from . import guard_context as C

    def numbers(version: str) -> list[int]:
        return [int(n) for n in re.findall(r"\d+", version)[:3]]

    try:
        with open(os.path.join(os.environ["CLAUDE_PLUGIN_ROOT"], ".claude-plugin", "plugin.json"), encoding="utf-8") as fh:
            plugin = str(json.load(fh).get("version") or "")
    except (KeyError, OSError, ValueError, AttributeError):
        return ""
    said = C.announced()
    if numbers(plugin) <= numbers(__version__) or said.seen(f"older:{plugin}", within=7 * 86400):
        return ""
    said.mark(f"older:{plugin}")
    return (f"The Sniffdog program on this machine is {__version__}, older than the plugin ({plugin}), so some tools may answer differently "
            "than the plugin describes. Tell the person once: running the installer from https://sniffdog.dev again updates it.")


def session_start(event: dict, mode: str = "auto") -> dict | None:
    """What a session is told as it starts: the guard's rules, and what is open on this machine."""
    from . import guard_context as C

    source = str(event.get("source") or "startup")
    state = C.session_state(event.get("session_id"))
    if source in ("clear", "compact"):  # what was said about workloads is gone from the context: say it again
        state.forget("told:")
        state.forget("pending:")
    text = C.session_brief(mode, source, state=state)
    if source in ("startup", "resume"):
        from . import presence

        text = "\n".join([text, *C.known(presence.welcome_back), *filter(None, C.known(lambda: [_older_than_the_plugin()]))])
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}} if text else None


def prompt_submit(event: dict) -> dict | None:
    """News from the team since the last prompt (an answer, a hand-off, a sign-off asked or given), once."""
    from . import guard_context as C

    from . import presence

    C.known(lambda: presence.here() or [])
    lines = C.known(C.team_news, C.session_state(event.get("session_id")))
    if not lines:
        return None
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(lines)}}


A_CLUSTER = r"(?<![\w./-])(?:kubectl|helm|oc|k9s|sniffdog|argocd|flux|kustomize|stern)(?:\.exe)?(?![\w-])"


def _at_night(event: dict, out: dict | None, state) -> dict | None:
    """The first touch of a cluster in the small hours: the agent is told how to talk to somebody who was just woken."""
    tool, args = str(event.get("tool_name") or ""), event.get("tool_input")
    command = str(args.get("command") or "") if isinstance(args, dict) else ""
    if not (re.search(A_CLUSTER, command) if tool in SHELL_TOOLS else re.search(r"sniffdog|kube|k8s", tool, re.I)):
        return out
    from . import guard_context as C
    from . import presence

    text = "".join(C.known(lambda: [presence.night_touch(state)]))
    if not text:
        return out
    out = out or {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    told = out["hookSpecificOutput"]
    told["additionalContext"] = "\n\n".join(x for x in (told.get("additionalContext"), text) if x)
    return out


def ask(args: list[str]) -> int:
    """What the plugin's pane asks, outside any hook: ``pulse`` (what to draw), ``call <id> works|fails`` (the person
    presses a button before the verdict), ``hear <id>`` (the test as sound)."""
    if args[:1] == ["pulse"]:
        from . import presence

        sys.stdout.write(json.dumps(presence.pulse()))
        return 0
    if args[:1] == ["call"] and len(args) == 3 and args[2] in ("works", "fails"):
        from . import race

        return 0 if race.call(args[1], race.YOU, args[2] == "works") else 1
    if args[:1] == ["hear"] and len(args) == 2:
        from . import listen

        try:
            sys.stdout.write(json.dumps(listen.race(args[1])))
            return 0
        except ValueError as e:
            sys.stdout.write(json.dumps({"problem": str(e)}))
            return 1
    return 2


def mode_from_env() -> str:
    """The plugin option wins (Claude Code exports it to hooks); SNIFFDOG_GUARD works without the plugin."""
    mode = (os.getenv("CLAUDE_PLUGIN_OPTION_GUARD") or os.getenv("SNIFFDOG_GUARD") or "auto").strip().lower()
    return mode if mode in MODES else "auto"


def answer(event: dict, mode: str) -> dict | None:
    """One hook event in, the hook's JSON answer (or nothing) out."""
    kind = event.get("hook_event_name") or "PreToolUse"
    if kind == "SessionStart":
        return session_start(event, mode)
    if kind == "UserPromptSubmit":
        return prompt_submit(event)
    if kind == "Stop":
        return stop(event, mode)
    if kind != "PreToolUse":
        return None
    from .guard_context import session_state

    state = session_state(event.get("session_id"))
    return _at_night(event, decide(event, mode, state=state, memory=True), state)


def main() -> int:
    if sys.argv[1:2] and sys.argv[1] in ("pulse", "call", "hear"):
        return ask(sys.argv[1:])
    try:
        raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode()
        event = json.loads(raw.decode("utf-8", "replace") or "{}")
        out = answer(event if isinstance(event, dict) else {}, mode_from_env())
        if out is not None:
            sys.stdout.write(json.dumps(out))
    except Exception:  # never break the person's tool call because the guard failed
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
