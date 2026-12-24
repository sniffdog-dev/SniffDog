"""`sniffdog doctor`: what this machine is connected to, what is missing, and the one thing to do about it.

The same checks brief the chat: its banner shows the cluster and the metrics source, and the agent is
told up front when one is missing, so it explains that instead of failing three tool calls first.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass

import typer
from rich.markup import escape

from . import llm


@dataclass
class Check:
    name: str
    ok: bool | None  # None: works only in part, optional and not set up, or nothing to say yet
    detail: str  # one short line: what was found
    fix: str = ""  # what to do about it
    optional: bool = False  # an extra: when it is not set up, the report folds it into one line
    more: str = ""  # the longer story, shown by `sniffdog doctor --all`


# ── the checks ───────────────────────────────────────────────────────────────

def check_model(deep: bool = True) -> Check:
    cfg, store = llm.LLMConfig.load(), llm.KeyStore()
    chain = llm.effective_chain(os.environ, cfg)
    if not chain:
        return Check("model", False, "No model provider is connected.",
                     "Run `sniffdog setup` and paste an API key (Anthropic, OpenAI, Groq, Google or OpenRouter).")
    spec = chain[0]
    provider, _, model = spec.partition(":")
    extra = f" (+{len(chain) - 1} fallback)" if len(chain) > 1 else ""
    if provider == "local":
        found = llm.find_local()
        where = f"{found[2]} at {found[0]}" if found else "a local server"
        backup = f" · {len(chain) - 1} API model{'s' if len(chain) > 2 else ''} as fallback" if len(chain) > 1 else ""
        return Check("model", True, f"{model} on this machine{backup}", more=f"served by {where}; your questions and evidence stay here"
                     + (" unless a fallback answers" if len(chain) > 1 else ""))
    if provider not in llm.PROVIDERS:
        return Check("model", True, f"{spec}{extra} · not checked (no key needed)")
    key = store.get(provider)
    if not key:
        return Check("model", False, f"{spec} has no API key.",
                     f"Run `sniffdog setup --provider {provider}` (or set {llm.PROVIDERS[provider].env}).")
    where = f"key in {store.where(provider) or 'the key store'}"
    whose = f" · {llm.borrowed(spec)}" if llm.borrowed(spec) else ""
    if not deep:
        return Check("model", True, f"{spec}{extra} · key found{whose}", more=where)
    result = llm.check_key(provider, key, model=model)
    if result.ok:
        return Check("model", True, f"{spec}{extra} · answered{whose}", more=where)
    return Check("model", False, f"{spec}: {result.status.replace('_', ' ')} ({result.detail}){whose}", result.advice)


def check_tool_calls(deep: bool = True) -> Check:
    """How well the model in use calls Sniffdog's tools (toolcheck.py): its live record, else a short probe."""
    from . import toolcheck

    chain = llm.effective_chain(os.environ, llm.LLMConfig.load())
    if not chain:
        return Check("tool calls", None, "no model to check yet")
    spec = chain[0]
    report = toolcheck.last_probe(spec)
    if report is not None and report.get("of") and report.get("ok") == 0 and deep:
        report = None  # a probe where nothing worked is checked again: the setting may have changed since
    if report is None and deep:
        try:
            from .agent import make_model

            report = toolcheck.probe(make_model(spec), spec)
        except Exception as exc:  # noqa: BLE001 - doctor reports, it does not crash
            return Check("tool calls", None, f"could not check {spec}: {type(exc).__name__}: {str(exc)[:120]}")
    live = toolcheck.reliability(spec, spec.partition(":")[2])
    data = toolcheck._load()
    row = data.get(spec) if int((data.get(spec) or {}).get("calls", 0)) else (data.get(spec.partition(":")[2]) or {})
    row = row or {}
    record = (f" · {round(live * 100)}% of {row['calls']} real calls clean"
              if live is not None and int(row.get("calls", 0)) >= toolcheck.MIN_CALLS else "")
    if report is None:
        return Check("tool calls", None, f"not measured yet{record}")
    more = " ".join(filter(None, [
        f"measured on {spec}.",
        "Its reported token counts look off, so the cost Sniffdog shows may be wrong."
        if report.get("usage_honest") is False else ""]))
    if deep and (n := llm.room(spec)) is not None and n < llm.LEAST_ROOM:  # what it got wrong may be what it never saw
        return Check("tool calls", False, f"the model reads only {n:,} tokens at once, and Sniffdog's instructions alone are about 6,000",
                     llm.MORE_ROOM, more=more)
    ok = report["ok"] == report["of"] and (live is None or live >= toolcheck.UNRELIABLE)
    if report["of"] and report["ok"] == 0:  # not one call worked: the agent can't investigate at all
        why = " ".join(str(r.get("why", "")) for r in report.get("results", []))
        fix = ("The model refused a setting Sniffdog sent. Change how hard it thinks with `/thinking` in the chat or "
               "`sniffdog setup --thinking ... --effort ...`, or put another model first with `sniffdog setup`."
               if any(w in why for w in ("thinking", "effort", "not supported")) else
               "Not one tool call worked, so the agent can't investigate. Put another model first in the chain with "
               "`sniffdog setup`, then run `sniffdog doctor` again.")
        return Check("tool calls", False, f"{_worked(report)}{record}", fix, more=more)
    fix = "" if ok else ("Sniffdog checks every tool call and sends broken ones back, but this model needs that "
                         "often; a stronger model first in the chain (`sniffdog setup`) will investigate faster.")
    return Check("tool calls", ok if ok else None, f"{_worked(report)}{record}", fix, more=more)


def _worked(report: dict) -> str:
    """How many of the probe's tool calls worked, and the first that didn't, in a few words."""
    bad = [r for r in report.get("results", []) if not r["ok"]]
    words = f"{report['ok']} of {report['of']} worked"
    return words + (f": {bad[0]['probe']} ({str(bad[0].get('why', ''))[:80]})" if bad else "")


def check_cluster():
    """(the check, the cluster status, an API client or None)."""
    from backend.harness import kube

    status = kube.cluster_status()
    if not status.ok:
        return Check("cluster", False, status.problem, status.fix), status, None
    api = kube.api_client()
    version = f" · Kubernetes {status.version}" if status.version else ""
    return Check("cluster", True, f"{status.context}{version}"), status, api


def check_access(api) -> Check:
    """Can this identity do what Sniffdog needs: read to investigate, create deployments to test on a copy. In the whole
    cluster, or in the namespace of its context: many accounts have just one."""
    from backend.harness import kube, rights
    from backend.harness.undo import default_namespace

    where, namespace = "", ""
    read = kube.can_i(api, "list", "pods")
    if read is None:
        return Check("access", None, "could not ask the cluster what this account may do")
    if read is False:
        namespace = default_namespace()
        read = kube.can_i(api, "list", "pods", namespace=namespace)
        where = f" in {namespace}"
    if read is False:
        return Check("access", False, f"This account can't read pods, neither in the whole cluster nor in {namespace}.",
                     "Ask for the built-in role `view`. If you have it in another namespace, make that the one of your context: "
                     "`kubectl config set-context --current --namespace=<name>`.")
    lacks = rights.missing(api, namespace, rights.ON_A_COPY)
    if lacks and not namespace:  # not in every namespace: then perhaps in the one it works in
        namespace = default_namespace()
        lacks = rights.missing(api, namespace, rights.ON_A_COPY)
    if lacks:
        return Check("access", None, f"can investigate{where}, but can't test a fix on a copy in {namespace}: it lacks {rights.words(lacks)}",
                     f"To test fixes, ask for these rights in the workload's namespace: {rights.HOW_TO_GET_THEM}")
    return Check("access", True, f"can read pods and events{where} · can test a fix on a copy" + (f" in {namespace}" if namespace else ""))


def _who_counts(http) -> list[str] | None:
    """Whose way of counting an app's requests is found in this store; None when it does not list its names."""
    from backend.harness.families import who_counts

    try:
        return who_counts([n for n in http.get("/api/v1/label/__name__/values").json()["data"] if isinstance(n, str)])
    except Exception:  # noqa: BLE001 - one sentence less, and nothing else
        return None


def check_metrics(api) -> Check:
    from backend.harness import prometheus, stores
    from backend.harness.prometheus import find_prometheus, trouble, why_none

    found = find_prometheus(api)
    if found is None:
        return Check("metrics", False, *why_none())
    if said := trouble(found):
        return Check("metrics", False, *said)
    have, refused = {}, ""
    try:
        with found.client(timeout=8) as http:
            for name, query in (("container", 'count(container_memory_working_set_bytes{pod!=""})'),
                                ("any container", "count(container_memory_working_set_bytes)"),
                                ("kube-state", "count(kube_pod_container_resource_limits)")):
                body = http.get("/api/v1/query", params={"query": query}).json()
                have[name] = bool((body.get("data") or {}).get("result"))
                refused = refused or (str(body.get("error") or "no reason given") if body.get("status") != "success" else "")
            counted = _who_counts(http)
    except Exception as exc:  # noqa: BLE001
        return Check("metrics", False, f"{found.words} did not answer ({type(exc).__name__}).",
                     "Check the URL (SNIFFDOG_PROMETHEUS_URL) or that the service is running.")
    if refused:
        return Check("metrics", False, f"{found.words} refuses what Sniffdog asks: {refused[:160]}",
                     "Its own log says more. Until it answers, fixes can't be measured.")
    if have["any container"] and not have["container"]:
        return Check("metrics", None, f"{found.words}, but its container metrics don't say which pod they are from "
                     "(they have no label `pod`)", "Give Sniffdog queries that fit your labels: "
                     "https://sniffdog.dev/docs/verification#own-queries")
    missing = [what for key, what in (("container", "container metrics (cAdvisor)"),
                                      ("kube-state", "kube-state-metrics")) if not have.get(key)]
    if missing and found.service and found.service.kind in ("Mimir", "Cortex"):
        return Check("metrics", None, f"{found.words}, but it has no {' or '.join(missing)}",
                     "If yours are kept under a tenant's name, set SNIFFDOG_PROMETHEUS_HEADERS=X-Scope-OrgID=<tenant>.")
    if missing:
        return Check("metrics", None, f"{found.words}, but it has no {' or '.join(missing)}",
                     "Memory, CPU and restart claims need those; the kube-prometheus-stack chart ships both.")
    more = [] if counted or counted is None else ["No app here counts its requests under a name Sniffdog knows, so errors and latency can't be "
                                                  "measured yet: https://sniffdog.dev/docs/verification#app-metrics"]
    if stores.in_the_open(found.url) and (stores.login_header(found.url) or "Authorization" in found.headers):
        more.insert(0, "The login for it goes over plain http, so others can read it on the way.")
    if found.service is not None and (other := prometheus.recall().get("other")):
        more.insert(0, f"{other} looks just as right: `sniffdog connect` chooses between them.")
    apps = f" · requests counted by {', '.join(counted[:4])}{f' and {len(counted) - 4} more' if len(counted) > 4 else ''}" if counted else ""
    return Check("metrics", True, f"{found.words}{apps}", more=" ".join(more))


def _beside_sniffdog(name: str) -> bool:
    """Is a program installed next to `sniffdog` itself (the folder may not be on PATH in a virtualenv)?"""
    import sys
    from pathlib import Path

    return any(Path(sys.argv[0]).resolve().parent.glob(f"{name}*"))


def check_guard() -> Check:
    """The program the Claude Code plugin's hook runs before a shell command."""
    if shutil.which("sniffdog-guard") or _beside_sniffdog("sniffdog-guard"):
        return Check("guard", True, "sniffdog-guard is installed (it stops untested changes to a live cluster)")
    return Check("guard", False, "sniffdog-guard is not on PATH, so the plugin's cluster guard can't run.",
                 "Reinstall Sniffdog with the installer from sniffdog.dev, then restart Claude Code.")


def _plugin_installed() -> bool:
    """Has Claude Code installed the Sniffdog plugin (its own record of installed plugins)?"""
    from pathlib import Path

    try:
        plugins = json.loads((Path.home() / ".claude" / "plugins" / "installed_plugins.json").read_text("utf-8"))
        return any(str(k).startswith("sniffdog@") for k in (plugins.get("plugins") or {}))
    except (OSError, ValueError, AttributeError):
        return False


def check_claude_code() -> Check:
    plugin = "In Claude Code: /plugin marketplace add sniffdog-dev/sniffdog_plugin, then /plugin install sniffdog@sniffdog"
    if not shutil.which("claude"):
        return Check("claude code", None, "not installed here", plugin, optional=True,
                     more="With the plugin, Claude's fixes are tested on a copy before they reach the cluster.")
    if _plugin_installed():
        return Check("claude code", True, "the Sniffdog plugin is installed")
    return Check("claude code", None, "installed, without the Sniffdog plugin", plugin, optional=True)


def check_team() -> Check:
    from .backends import load_credentials

    creds = load_credentials()
    if not creds:
        return Check("team", None, "solo", "Sniffdog Team shares fixes, verdicts and approvals with up to 10 people: "
                                           "https://sniffdog.dev/pricing", optional=True)
    from . import addons

    t = addons.team()
    if t is None:
        return Check("team", False, f"logged in to {creds['server']}, but Sniffdog Team is not installed: working solo",
                     "`sniffdog team install`")
    ok, detail, fix = t.doctor_check(creds)
    return Check("team", ok, detail, fix)


def check_gitops() -> Check:
    from pathlib import Path

    if os.getenv("SNIFFDOG_GITOPS_CONFIG") or Path(".sniffdog/gitops.yaml").exists():
        return Check("gitops", True, "proven fixes open pull requests")
    return Check("gitops", None, "not set up: proven fixes are applied to the cluster directly",
                 "Add .sniffdog/gitops.yaml to open pull requests instead.", optional=True)


def check_local_model() -> Check:
    """Is a model served on this machine that the agent uses first (private, no API key)?"""
    found = llm.find_local()
    if found:
        return Check("local model", True, f"{found[1]} served by {found[2]}: used first, API models only as fallback")
    return Check("local model", None, "none: the agent uses your API model",
                 "To keep investigations on this machine, serve a model with mistral.rs or Ollama, then run "
                 "`sniffdog connect`", optional=True)


def check_forecaster() -> Check:
    """The bundled forecaster loads and answers (it is what `sniffdog brief` warns from)."""
    try:
        import time

        import numpy as np

        from backend.harness import forecast as F

        t0 = time.perf_counter()
        F.Toto.predict(np.linspace(100, 200, F.CONTEXT, dtype=np.float32)[None, :])
        ms = (time.perf_counter() - t0) * 1000
    except Exception as exc:  # noqa: BLE001
        return Check("forecaster", False, f"the forecaster could not run: {str(exc).splitlines()[0][:160]}",
                     "Reinstall Sniffdog; the model ships with it.")
    return Check("forecaster", True, "ready", more=f"Toto 2.0 on this machine (first forecast in {ms:.0f} ms) warns when "
                                                   "memory or a volume is heading for its limit.")


def check_undo_timer(api) -> Check:
    """Can `sniffdog try` arm its undo in the cluster (so it fires even when the laptop closes)?"""
    from backend.harness import kube, rights
    from backend.harness.undo import default_namespace

    ns = default_namespace()
    if kube.can_i(api, "create", "cronjobs", "batch", ns) is None:
        return Check("undo timer", None, "could not ask the cluster whether the timer can be armed there")
    if lacks := rights.missing_for_undo(api, ns):
        return Check("undo timer", None, f"in the terminal only in {ns}: this account lacks {rights.words(lacks)}",
                     "That is enough to use `sniffdog try`; the undo then fires only while its terminal stays open.")
    return Check("undo timer", True, "runs in the cluster, so it fires even if this terminal closes",
                 more=f"checked in namespace {ns}")


def check_sandbox(api) -> Check:
    """Can `sniffdog sandbox` run here: the vcluster CLI, and a network plugin that enforces its walls?"""
    from backend.harness import kube

    from backend.harness import programs

    if not programs.find("vcluster"):
        return Check("sandbox", None, "not set up: the vcluster CLI is not installed",
                     "Install it (open source) from https://www.vcluster.com/docs/vcluster/ to give agents a walled "
                     "copy of a workload to experiment on.", optional=True)
    try:
        items = kube.get_json(api, "/apis/apps/v1/namespaces/kube-system/daemonsets", timeout=6).get("items") or []
    except Exception:  # noqa: BLE001
        items = []
    names = " ".join((d.get("metadata") or {}).get("name", "") for d in items)
    plugin = next((p for p in ("cilium", "calico", "antrea", "kube-router", "weave") if p in names), "")
    if plugin:
        return Check("sandbox", True, f"vcluster found; {plugin} enforces the walls",
                     more="Each sandbox still checks its walls with a probe before it starts.")
    return Check("sandbox", None, "vcluster found, but no network plugin seen that enforces the walls",
                 "Each sandbox checks its walls with a probe and refuses to start when they leak.", optional=True)


def check_slack() -> Check:
    from . import slack

    if not slack.configured():
        return Check("slack", None, "not connected",
                     "Run `sniffdog setup --slack` for the brief and every change in a channel, with Keep / Undo / "
                     "Approve buttons.", optional=True)
    from .slack_setup import health

    ok, said, fix = health()
    return Check("slack", ok, said, fix, more="" if fix else "The buttons work while `sniffdog brief --live` runs.")


def check_blackbox() -> Check:
    import time

    from .blackbox import Store

    store = Store.existing()
    if store is None:
        return Check("black box", None, "not recording: the brief reads only what the cluster still keeps",
                     "Run `sniffdog brief --live` to keep each death's last logs and events as it happens.", optional=True)
    s = store.summary()
    beat = s.get("heartbeat")
    if beat and time.time() - beat < 120:
        return Check("black box", True, f"recording {s.get('scope') or ''}; {s['deaths']} deaths kept".strip())
    return Check("black box", None, f"not running now; {s['deaths']} deaths kept from earlier",
                 "Run `sniffdog brief --live` (in tmux, or as a service) to keep recording.", optional=True)


# ── reports ──────────────────────────────────────────────────────────────────

def preflight() -> list[Check]:
    """The two things a chat depends on, quickly: the cluster and where metrics come from."""
    mode = os.getenv("SNIFFDOG_HARNESS_EXECUTOR", "auto").strip().lower()
    if mode == "simulated":
        return [Check("cluster", None, "simulated (demo mode: nothing real is changed)")]
    if mode not in ("auto", "k8s"):
        return []  # plan-only: no cluster is used
    cluster, _, api = check_cluster()
    if api is None:
        return [cluster, Check("metrics", None, "not checked: no cluster")]
    return [cluster, check_metrics(api)]


def environment_text(checks: list[Check]) -> str:
    """What the agent should know about this session before its first tool call."""
    by = {c.name: c for c in checks}
    lines = []
    cluster, metrics = by.get("cluster"), by.get("metrics")
    if cluster is not None and cluster.ok:
        lines.append(f"cluster: connected ({cluster.detail})")
    elif cluster is not None and cluster.ok is False:
        lines.append(f"cluster: NOT CONNECTED. {cluster.detail} Do not call the k8s_* tools: they will fail. Tell "
                     f"the user this and how to fix it: {cluster.fix}")
    if metrics is not None and metrics.ok:
        lines.append(f"metrics: {metrics.detail}")
    elif metrics is not None and cluster is not None and cluster.ok:
        lines.append(f"metrics: NOT AVAILABLE. {metrics.detail} promql_query will not work and a fix cannot be "
                     f"measured until this is fixed: {metrics.fix}")
    return "\n".join(lines)


def check_home() -> list[Check]:
    """Whether Sniffdog can keep its records. Said only when it can't: then nearly everything fails, and each thing in its own way."""
    from .unexpected import home_trouble

    said, _, fix = home_trouble().partition(". ")
    return [Check("records", False, f"{said}.", fix)] if said else []


def run_all(deep: bool = True, plugin: bool = False) -> list[Check]:
    """Everything the CLI needs; or, for the Claude Code plugin, the guard instead of a model key."""
    checks = check_home() + ([check_guard()] if plugin else [check_model(deep), check_tool_calls(deep), check_local_model()])
    cluster, _, api = check_cluster()
    checks.append(cluster)
    if api is not None:  # without a cluster there is nothing to say about access or metrics yet
        checks += [check_access(api), check_metrics(api), check_undo_timer(api), check_sandbox(api)]
    checks.append(check_forecaster())
    checks.append(check_blackbox())
    checks.append(check_slack())
    return checks + ([] if plugin else [check_claude_code()]) + [check_gitops(), check_team()]


def _mark(c: Check) -> tuple[str, str]:
    if c.ok is None:
        return ("·", "muted") if c.optional else ("!", "change")  # an extra not set up, or a check that works in part
    return ("✓", "ok") if c.ok else ("✗", "bad")


def _styled(text: str, style: str = ""):
    """A check's words with each `command` set in bold instead of wrapped in backticks."""
    from rich.text import Text

    out = Text(style=style)
    for i, part in enumerate(text.split("`")):
        out.append(part, style="bold" if i % 2 else None)
    return out


def checks_table(checks: list[Check], full: bool = False):
    """The checks as rows: a mark and a name, then what was found; under it what to do, and with `full` the longer
    story."""
    from rich.table import Table
    from rich.text import Text

    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for c in checks:
        mark, style = _mark(c)
        found = _styled(c.detail, "muted" if c.ok is None and c.optional else "")
        if c.fix and c.ok is not True:
            found.append_text(_styled("\n" + c.fix, "muted"))
        if full and c.more:
            found.append_text(_styled("\n" + c.more, "muted"))
        table.add_row(Text(f"{mark} {c.name}", style=style), found)
    return table


def render(console, checks: list[Check], full: bool = False) -> None:
    """One line a check; the extras that are not set up fold into one line (all of them, in full, with `full`)."""
    from rich.padding import Padding

    extras = [c for c in checks if c.optional and c.ok is not True]
    shown = checks if full else [c for c in checks if c not in extras]
    console.print(Padding(checks_table(shown, full=full), (0, 0, 0, 2)))
    if extras and not full:
        console.print(f"\n  [muted]not set up (optional):[/] {escape(' · '.join(c.name for c in extras))}")
        console.print("  [muted][bold]sniffdog doctor --all[/] says what each one adds and how to set it up.[/]")


def doctor(as_json: bool = typer.Option(False, "--json", help="machine-readable"),
           everything: bool = typer.Option(False, "--all", "-a", help="every check in full, with the optional extras "
                                                                     "and how to set each one up"),
           quick: bool = typer.Option(False, "--quick", help="skip the real call that tests the model key"),
           plugin: bool = typer.Option(False, "--plugin", help="check what the Claude Code plugin needs: the guard "
                                                               "instead of a model key (Claude does the thinking)")):
    """Check everything Sniffdog needs: the model, the cluster, permissions and metrics. Says what to fix."""
    from .cli import console

    if as_json:
        checks = run_all(deep=not quick, plugin=plugin)
    else:
        with console.status("[muted]checking the model, the cluster and the metrics…[/]", spinner="dots"):
            checks = run_all(deep=not quick, plugin=plugin)
    broken = [c for c in checks if c.ok is False]
    from . import telemetry

    state = {c.name: c.ok for c in checks}
    telemetry.event("doctor", plugin=plugin, model_ok=state.get("model"), cluster_ok=state.get("cluster"),
                    access_ok=state.get("access"), metrics_ok=state.get("metrics"))
    if as_json:
        typer.echo(json.dumps([asdict(c) for c in checks], indent=2))
        raise typer.Exit(1 if broken else 0)
    console.print("[accent]sniffdog[/] · doctor\n")
    render(console, checks, full=everything)
    console.print()
    if broken:
        n = len(broken)
        console.print(f"[bad]{n} thing{'s' if n != 1 else ''} to fix[/] [muted](the ✗ lines above), then run "
                      "[bold]sniffdog doctor[/] again.[/]")
        raise typer.Exit(1)
    console.print("[ok]Ready.[/] " + ("Ask Claude to fix something in the cluster; its fixes are tested on a copy first."
                                      if plugin else "Run [bold]sniffdog[/] and describe a symptom, or paste an alert.")
                  + ("" if plugin else "\n[muted][bold]sniffdog brief[/] shows what died overnight.[/]"))
