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
import shlex
import sys
from dataclasses import dataclass

MODES = ("auto", "block", "ask", "off")
SHELL_TOOLS = {"Bash", "PowerShell"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit"}
A_DEPLOYMENT = re.compile(r"(?:deployments?|deploy)(?:\.apps)?[/ ]([a-z0-9][a-z0-9.-]*)", re.I)

KUBE = {"kubectl", "oc", "k", "kubecolor"}  # "k" is the usual alias; it only matters with a write verb
KUBE_VALUE_FLAGS = {"-n", "--namespace", "--context", "--cluster", "--kubeconfig", "--user", "-s", "--server",
                    "--token", "--as", "--as-group", "--request-timeout"}
KUBE_WRITES = {"apply", "create", "replace", "patch", "edit", "delete", "scale", "autoscale", "label", "annotate",
               "set", "rollout", "cordon", "uncordon", "drain", "taint", "expose", "run"}
KUBE_READS = {"get", "describe", "logs", "top", "explain", "version", "config", "auth", "diff", "wait", "events",
              "api-resources", "api-versions", "cluster-info", "completion", "plugin", "kustomize", "port-forward",
              "proxy", "attach", "exec", "cp", "debug", "certificate"}
KUBE_VERBS = KUBE_WRITES | KUBE_READS
ROLLOUT_READS = {"status", "history"}
HELM_WRITES = {"install", "upgrade", "rollback", "uninstall", "delete"}
RUNNERS = {"uv", "poetry", "pipx", "hatch", "pdm"}
SHELLS = {"bash", "sh", "zsh", "pwsh", "powershell"}
PREFIXES = {"sudo", "env", "time", "exec", "command", "nohup", "nice", "ionice", "stdbuf", "doas", "setsid"}
# programs that run another command after their own options: `timeout 30 kubectl ...`, `watch -n 5 kubectl ...`
WRAPPERS = {"timeout", "watch", "xargs", "parallel", "strace", "ltrace", "chronic", "unbuffer", "flock", "retry"}
SUBSHELL = re.compile(r"\$\(([^()]*)\)|`([^`]*)`|<\(([^()]*)\)")
DEPLOYMENT = {"deployment", "deployments", "deploy", "deployment.apps", "deployments.apps"}
PODS = {"pod", "pods", "po"}
# what `sniffdog try` can put back (backend.harness.undo.COVERAGE), as kubectl names them
TIMER_KINDS = DEPLOYMENT | {"statefulset", "statefulsets", "sts", "statefulset.apps", "statefulsets.apps",
                            "daemonset", "daemonsets", "ds", "daemonset.apps", "daemonsets.apps", "configmap",
                            "configmaps", "cm", "service", "services", "svc", "horizontalpodautoscaler",
                            "horizontalpodautoscalers", "hpa", "horizontalpodautoscaler.autoscaling",
                            "horizontalpodautoscalers.autoscaling"}
NO_TIMER_VERBS = {"cordon", "uncordon", "drain", "taint", "run"}  # nodes, and bare pods: nothing the timer restores
TYPED_VERBS = {"delete", "scale", "autoscale", "label", "annotate", "patch", "edit", "expose", "rollout", "set"}
READ_TARGET_VERBS = {"get", "describe", "logs", "top", "rollout"}
READ_VALUE_FLAGS = KUBE_VALUE_FLAGS | {"-c", "--container", "-l", "--selector", "-o", "--output", "--tail", "--since",
                                       "--since-time", "--field-selector", "--sort-by", "-f", "--filename",
                                       "--limit-bytes", "--max-log-requests", "--pod-running-timeout", "--chunk-size",
                                       "--timeout", "--template", "--revision"}
POD_OF_DEPLOYMENT = re.compile(r"^([a-z0-9](?:[-a-z0-9.]*[a-z0-9])?)-[a-z0-9]{5,10}-[a-z0-9]{5}$")
REDIRECT_SECONDS = 15 * 60  # an identical change within this long is put to the person instead of redirected again
SEPARATORS = {"&&", "||", ";", "|", "&", ";;", "\n"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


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


def _namespace_of(segment: str):
    """The namespace a kubectl command names (the last one wins, as in kubectl), ALL_NAMESPACES for -A, or None."""
    tokens = _tokens(segment)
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
    return found


@dataclass
class Hit:
    segment: str
    proposal: dict | None = None
    kind: str = "cluster"  # or "approval": an agent approving or promoting a fix itself
    wrapped: bool = False  # run under `sniffdog try`: the change has an undo timer
    timer: bool = True  # could `sniffdog try` put this change back? (not a node operation, a bare pod, every namespace)
    tool: str = ""  # "<server>: <tool>" when the change is an MCP tool call, not a shell command
    namespace: object = None  # the namespace it names, ALL_NAMESPACES, or None when it names none


# --- reading commands ---------------------------------------------------------------------------

def _tokens(command: str) -> list[str]:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:  # unbalanced quotes: fall back to a rough split
        return re.sub(r"(&&|\|\||[;|&])", r" \1 ", command.replace("'", " ").replace('"', " ")).split()


def _segments(tokens: list[str]) -> list[list[str]]:
    out, cur = [], []
    for t in tokens:
        if t in SEPARATORS or (t and set(t) <= set(";&|")):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(t)
    if cur:
        out.append(cur)
    return out


def _program(tok: str) -> str:
    name = re.split(r"[\\/]", tok)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def classify(command: str, _depth: int = 0) -> Hit | None:
    """The first part of a shell command that would change a live cluster, or None."""
    command = command or ""
    for seg in _segments(_tokens(command)):
        hit = _classify_segment(seg)
        if hit:
            return hit
    if _depth < 3:  # commands inside $(...), backticks and <(...) run too
        for m in SUBSHELL.finditer(command):
            hit = classify(next(g for g in m.groups() if g is not None), _depth + 1)
            if hit:
                return hit
    return None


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


def _sniffdog(seg: list[str], args: list[str]) -> Hit | None:
    if _approves(args):
        return Hit(" ".join(seg), kind="approval")
    words = [a for a in args if not a.startswith("-")]
    if words[:1] == ["try"]:
        # `sniffdog try -- kubectl ...` still changes the live cluster: judge the command it wraps
        for i, a in enumerate(args):
            if _program(a) in KUBE | SHELLS | RUNNERS | {"helm"}:
                hit = _classify_segment(args[i:])
                if hit is not None:
                    hit.wrapped = True
                return hit
    return None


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
    """kubectl pointed explicitly at a live sandbox: its kubeconfig file or its context. Only the agent's own
    virtual cluster changes, so the guard lets it through."""
    wanted: list[tuple[str, str]] = []
    if env.get("KUBECONFIG"):
        wanted.append(("kubeconfig", env["KUBECONFIG"]))
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if a == "--kubeconfig":
            wanted.append(("kubeconfig", nxt))
        elif a.startswith("--kubeconfig="):
            wanted.append(("kubeconfig", a.split("=", 1)[1]))
        elif a == "--context":
            wanted.append(("context", nxt))
        elif a.startswith("--context="):
            wanted.append(("context", a.split("=", 1)[1]))
    if not wanted:
        return False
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


def _classify_segment(seg: list[str]) -> Hit | None:
    env: dict[str, str] = {}
    while seg and (ASSIGNMENT.match(seg[0]) or _program(seg[0]) in PREFIXES):
        if ASSIGNMENT.match(seg[0]):
            k, _, v = seg[0].partition("=")
            env[k] = v
        seg = seg[1:]
    if not seg:
        return None
    prog, args = _program(seg[0]), seg[1:]
    if prog in RUNNERS and args[:1] == ["run"]:
        return _classify_segment(args[1:])
    if prog == "sniffdog":
        return _sniffdog(seg, args)
    if prog in {"python", "python3", "py"} and args[:2] == ["-m", "sniffdog"]:
        return _sniffdog(seg, args[2:])
    if prog in WRAPPERS:
        # skip the wrapper's own options and arguments: the first kubectl, helm, shell or sniffdog word starts the command
        for i, a in enumerate(args):
            if _program(a) in KUBE | SHELLS | RUNNERS | {"helm", "sniffdog"}:
                return _classify_segment(args[i:])
        return None
    if prog in SHELLS:
        for i, a in enumerate(args[:-1]):
            if a.lower() in {"-c", "-command"}:
                return classify(args[i + 1])
        return None
    if prog in KUBE:
        if _targets_sandbox(args, env):
            return None
        return _kube(seg)
    if prog == "helm":
        verb = next((a for a in args if not a.startswith("-")), "")
        if verb in HELM_WRITES and not _dry_run(args):
            return Hit(" ".join(seg))
    return None


def _dry_run(args: list[str]) -> bool:
    return any((a.startswith("--dry-run") and a != "--dry-run=none") or a == "--local" for a in args)


def _kube(seg: list[str]) -> Hit | None:
    args, ns, i = seg[1:], None, 0
    while i < len(args) and args[i].startswith("-"):
        flag = args[i].split("=", 1)[0]
        value = args[i].split("=", 1)[1] if "=" in args[i] else (args[i + 1] if i + 1 < len(args) else None)
        if flag in {"-n", "--namespace"}:
            ns = value
        i += 1 if "=" in args[i] or flag not in KUBE_VALUE_FLAGS else 2
    if i >= len(args):
        return None
    verb, rest = args[i], args[i + 1:]
    if verb not in KUBE_VERBS and rest and rest[0] in KUBE_VERBS:
        verb, rest = rest[0], rest[1:]  # the value of a global flag we do not know, e.g. `--v 6`
    if verb not in KUBE_WRITES or _dry_run(rest):
        return None
    if verb == "rollout" and (not rest or rest[0] in ROLLOUT_READS):
        return None
    hit = Hit(" ".join(seg), timer=_timer_covers(verb, rest))
    if verb == "set" and rest:
        hit.proposal = _set_proposal(rest[0], rest[1:], ns)
    return hit


def _positionals(args: list[str], value_flags: set[str]) -> list[str]:
    """The words of a kubectl command that are not flags or a flag's value."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("-"):
            i += 1 if "=" in a or a.split("=", 1)[0] not in value_flags else 2
            continue
        out.append(a)
        i += 1
    return out


def _timer_covers(verb: str, rest: list[str]) -> bool:
    """Would `sniffdog try` be able to put this change back? It restores Deployments, StatefulSets, DaemonSets,
    ConfigMaps, Services and autoscalers of one namespace. When the kind cannot be told (a file), assume it can."""
    if verb in NO_TIMER_VERBS or any(a in ("-A", "--all-namespaces") or a.startswith("--all-namespaces=") for a in rest):
        return False
    if verb not in TYPED_VERBS or any(a in ("-f", "--filename", "-k", "--kustomize") or a.startswith(("--filename=", "-f="))
                                      for a in rest):
        return True
    words = _positionals(rest, READ_VALUE_FLAGS)
    if verb in ("rollout", "set"):
        words = words[1:]  # the sub-command: `rollout restart`, `set env`
    if not words:
        return True
    kinds = words[0].split("/", 1)[0].lower().split(",")
    return all(k in TIMER_KINDS for k in kinds)


def workload_of_pod(pod: str) -> str:
    """`checkout-7d9f8c6b5-x2x4q` → `checkout`; "" for a name that is not a Deployment's pod."""
    m = POD_OF_DEPLOYMENT.match(pod or "")
    return m.group(1) if m else ""


def read_target(command: str) -> tuple[str | None, str] | None:
    """The (namespace, deployment) a read-only kubectl command looks at: `kubectl -n shop logs deploy/checkout`,
    `kubectl describe pod checkout-7d9f8c6b5-x2x4q`. None when it names no single deployment or pod of one."""
    for seg in _segments(_tokens(command or "")):
        while seg and (ASSIGNMENT.match(seg[0]) or _program(seg[0]) in PREFIXES):
            seg = seg[1:]
        if seg and _program(seg[0]) in WRAPPERS:  # `timeout 30 kubectl ...`: the kubectl word starts the command
            seg = next((seg[i:] for i, a in enumerate(seg) if _program(a) in KUBE), [])
        if not seg or _program(seg[0]) not in KUBE:
            continue
        words = _positionals(seg[1:], READ_VALUE_FLAGS)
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
        if workload:
            named = _namespace_of(" ".join(seg))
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
    if rtype.lower() not in DEPLOYMENT or not name:
        return None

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
    workload = {"namespace": ns, "deployment": name} if ns else {"deployment": name}
    return {"workload": workload, "change": change}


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
    return f"`{_short(hit.segment)}`"


def _under_timer(hit: Hit) -> str:
    return ("the same change made with kubectl, as `sniffdog try --detach -- kubectl ...`" if hit.tool
            else "`sniffdog try --detach -- <the same command>`")


def _redirect_reason(hit: Hit) -> str:
    args = json.dumps(hit.proposal)
    missing_ns = "" if "namespace" in hit.proposal["workload"] else (
        " Add the workload's namespace (kubectl would have used the current context's).")
    return (
        f"Sniffdog stopped {_what(hit)}: it changes a live workload without a test. Send the fix to "
        "the Sniffdog referee instead. It runs on this machine (the sniffdog MCP tools), and submitting changes "
        "nothing in the cluster: it records the fix for a person to approve a test on a copy. Call the sniffdog "
        f"submit_fix tool with {args}, and add a claim for what the fix "
        "should change: {\"metric\": \"error_rate\" | \"p99_latency\" | \"memory_usage\" | ..., \"direction\": "
        f"\"down\" | \"up\", \"min_effect_pct\": N}}.{missing_ns} Then call ask_person with the submission id: "
        "the person decides (in a dialog, or at their terminal), and get_verdict reports the result. Don't say the "
        "fix worked until the verdict is proven. If the person wants the change live now rather than tested first, "
        f"run {_under_timer(hit)}: they are asked, and it reverts by itself unless they keep it."
    )


def _block_reason(hit: Hit) -> str:
    return (
        f"Sniffdog stopped {_what(hit)}: it changes the live cluster without a test. If it is a fix "
        "to a deployment's image, env or resources, send it through the sniffdog submit_fix tool so it is proven "
        "on a copy first. Otherwise ask the person to run it themselves."
    )


def _undo_reason(hit: Hit) -> str:
    again = "call the tool again" if hit.tool else "run the original command again"
    return (
        f"Sniffdog stopped {_what(hit)}: it changes the live cluster with no test and no way back. Run "
        f"{_under_timer(hit)} instead. The person is asked to allow it, and what it changes in Deployments, "
        "StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers reverts by itself (after 10 minutes by "
        "default, `--for` sets it) unless they keep it with `sniffdog try keep <id>`, which is theirs to run. "
        "Tell them the change id it prints, and anything it changed that the timer does not cover. If the undo timer cannot be used here (it says so and changes "
        f"nothing), tell the person why and {again}: they will be asked."
    )


def _approval_reason(hit: Hit) -> str:
    return (f"Sniffdog stopped `{_short(hit.segment)}`: that decision is for a person at their own terminal "
            "(approving or promoting a fix, signing one off, keeping a change, starting a tune, speaking in their "
            "name). Give them the command, or use the sniffdog tool that asks them; don't run it yourself.")


def _ask_reason(hit: Hit) -> str:
    if hit.wrapped and hit.timer:
        return (f"Sniffdog: `{_short(hit.segment)}` changes the live cluster. It runs under an undo timer: changes "
                "to Deployments, StatefulSets, DaemonSets, ConfigMaps, Services and autoscalers revert by themselves "
                "unless you keep them (sniffdog try keep). Anything else it changes stays.")
    if hit.wrapped:
        return (f"Sniffdog: `{_short(hit.segment)}` changes the live cluster, and the undo timer does not cover "
                "this kind of change: it will not revert by itself.")
    what = f"`{_short(hit.tool, 80)}` (`{_short(hit.segment)}`)" if hit.tool else f"`{_short(hit.segment)}`"
    return f"Sniffdog: {what} changes the live cluster without a test."


def _out(decision: str, reason: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": reason}}


def _recall(tool: str, tool_input: dict, shell: bool, state, reader: str = "", session: str = "") -> dict | None:
    """The first time a session reads a workload: what Sniffdog remembers about it (fixes tried there and how they
    went, notes, undo timers), added to the agent's context. Nothing known means nothing said."""
    from . import guard_context as C

    if shell:
        command = tool_input.get("command")
        target = read_target(command) if isinstance(command, str) else None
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
        hit = classify(command)
        if hit is not None:
            hit.namespace = _namespace_of(hit.segment)
    else:
        from . import guard_mcp

        hit = guard_mcp.classify(tool, tool_input)
        if tool.endswith("__submit_fix") and isinstance(tool_input.get("workload"), dict):
            _changes(state, tool_input["workload"].get("namespace"), tool_input["workload"].get("deployment"))
    if hit is None:
        return (_recall(tool, tool_input, shell, state, str(event.get("agent_id") or ""),
                        str(event.get("session_id") or ""))
                if memory and mode != "off" else None)
    workload = (hit.proposal or {}).get("workload") or {}
    named = hit.namespace
    namespace = None if named is ALL_NAMESPACES else (named or workload.get("namespace"))
    mode, rule = effective_mode(mode, namespace, rules)
    if mode == "off":
        return None
    why = ""
    if rule:
        why = f" (your team's rule for {rule['pattern']}: {rule['mode']}"
        why += ")" if namespace else ("; this names no single namespace, so the team's strictest rule applies"
                                      + (")" if hit.tool else ": add -n <namespace>)"))
    if hit.kind == "approval":
        return _out("deny", _approval_reason(hit))
    if hit.proposal is not None and memory:
        from . import scars as S

        why += ("\n" + S.told(S.in_change(hit.proposal), editing=False)).rstrip()
    target = workload.get("deployment") or next(iter(A_DEPLOYMENT.findall(hit.segment)), None)
    if mode != "block" and (mode == "ask" or hit.wrapped or hit.proposal is None):  # the person may let it through
        _changes(state, namespace, target)
    if mode == "ask":
        return _out("ask", _ask_reason(hit) + why)
    if mode == "auto" and hit.wrapped:
        return _out("ask", _ask_reason(hit) + why)  # under the undo timer: the person's call, proven first or not
    if hit.proposal is not None:
        return _out("deny", _redirect_reason(hit) + why + running_note(namespace, workload.get("deployment")))
    if mode == "block":
        return _out("deny", _block_reason(hit) + why)
    if hit.timer:  # auto: point to the undo timer once; the same change again goes to the person
        from .guard_context import key_for

        key = "undo:" + key_for(hit.tool + " " + hit.segment)
        if not state.seen(key, within=REDIRECT_SECONDS):
            state.mark(key)
            return _out("deny", _undo_reason(hit) + why)
    return _out("ask", _ask_reason(hit) + why)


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

        text = "\n".join([text, *C.known(presence.welcome_back)])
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


A_CLUSTER = re.compile(r"(?<![\w./-])(?:kubectl|helm|oc|k9s|sniffdog|argocd|flux|kustomize|stern)(?:\.exe)?(?![\w-])")


def _at_night(event: dict, out: dict | None, state) -> dict | None:
    """The first touch of a cluster in the small hours: the agent is told how to talk to somebody who was just woken."""
    tool, args = str(event.get("tool_name") or ""), event.get("tool_input")
    command = str(args.get("command") or "") if isinstance(args, dict) else ""
    if not (A_CLUSTER.search(command) if tool in SHELL_TOOLS else re.search(r"sniffdog|kube|k8s", tool, re.I)):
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
