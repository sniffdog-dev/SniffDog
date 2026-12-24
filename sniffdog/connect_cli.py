"""The `sniffdog connect` command: what `connect.discover()` found, and one arrow-key choice per decision."""

from __future__ import annotations

import asyncio
import concurrent.futures

import json
import os
import sys
import subprocess
import textwrap
import time
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from . import connect as C
from . import kit


NOT_ASKED = "not asked in the time a look takes"


def pick(message: str, options: list[tuple[Any, str]], default: Any = None) -> Any:
    """An arrow-key choice in the terminal (Enter picks, Ctrl+C means none). None without a terminal."""
    from .cli import _can_prompt

    if not options or not _can_prompt():
        return default
    from prompt_toolkit.formatted_text import HTML
    from prompt_toolkit.shortcuts import choice
    from prompt_toolkit.styles import Style

    style = Style.from_dict({"selected-option": "bold #34d399", "number": "#8b9bb4", "frame.border": "#10b981"})

    def ask():
        return choice(message=HTML(f"<b>{_esc(message)}</b>"), options=[(v, HTML(_esc(label))) for v, label in options],
                      default=default if any(v == default for v, _ in options) else options[0][0], style=style,
                      symbol="❯")

    try:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return ask()
        # inside the chat, whose event loop is running: choice() starts its own, so it runs on another thread
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            return pool.submit(ask).result()
    except (KeyboardInterrupt, EOFError):
        return None


def by_name(names: list[str]) -> str:
    """One of many names, typed: any part of it narrows the list. Empty when the person changes their mind."""
    from prompt_toolkit import prompt
    from prompt_toolkit.completion import FuzzyWordCompleter
    from prompt_toolkit.validation import Validator

    def ask() -> str:
        return prompt("Cluster: ", completer=FuzzyWordCompleter(names), complete_while_typing=True, validate_while_typing=False,
                      validator=Validator.from_callable(lambda text: not text.strip() or text.strip() in names,
                                                        error_message="Pick one from the list (arrow keys, Enter), or leave it empty")).strip()

    try:
        with concurrent.futures.ThreadPoolExecutor(1) as pool:  # inside the chat a loop is running already
            return pool.submit(ask).result()
    except (KeyboardInterrupt, EOFError):
        return ""


def short_model(model_id: str) -> str:
    """`hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M` reads as `Qwen3.5-4B-GGUF:Q4_K_M`."""
    return model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id


def _esc(text: str) -> str:
    import html

    return html.escape(text, quote=False)


# ── showing what was found ───────────────────────────────────────────────────

SHOWN = 12  # clusters listed by name; more are counted


def _clusters(con, clusters: list[C.Cluster]) -> None:
    """One line per cluster: those that answer first, then the others. When none does, what to do about it."""
    ordered = sorted(clusters, key=lambda c: (not c.current, not c.ok, c.ok is None))
    for c in ordered[:SHOWN]:
        mark = "[ok]✓[/]" if c.ok else "[muted]·[/]" if c.ok is None else "[bad]✗[/]"
        tail = f"{c.version}  {c.server}" if c.ok else NOT_ASKED if c.ok is None else textwrap.shorten(c.problem, 110, placeholder=" …")
        use = "  [accent]← in use[/]" if c.current else ""
        con.print(f"    {mark} [bold]{escape(c.context)}[/]  [muted]{escape(tail)}[/]{use}")
    more = ordered[SHOWN:]
    counted = [(sum(1 for c in more if c.ok is ok), words) for ok, words in (
        (True, "answer"), (False, "do not answer"), (None, "were not asked in the time a look takes"))]
    if more:
        con.print(f"    [muted]and {len(more)} more: {', '.join(f'{n} {words}' for n, words in counted if n)}[/]")
    if clusters and not any(c.ok for c in clusters):
        for fix in list(dict.fromkeys(c.fix for c in ordered if c.fix))[:2]:
            con.print(f"      {escape(fix)}")

def render(con, f: C.Found) -> None:
    con.print()
    con.print("  [bold]clusters[/]")
    if not f.clusters and not f.cloud:
        con.print("    [bad]✗[/] none found: no kubeconfig on this machine and no cloud CLI logged in")
    _clusters(con, f.clusters)
    local_down = [c for c in f.clusters if not c.ok and any(h in c.server for h in ("127.0.0.1", "localhost",
                                                                                     "host.docker.internal"))]
    if local_down and not any(c.ok for c in f.clusters):
        con.print("    [muted]· clusters on this machine (kind, minikube, k3d, Docker Desktop) answer only while Docker "
                  "or their VM is running[/]")
    for cc in f.cloud:
        con.print(f"    [read]☁[/] [bold]{cc.cloud}/{escape(cc.name)}[/] [muted]({escape(cc.where)}) not in your "
                  "kubeconfig yet[/]")
    for n in f.cloud_notes:
        con.print(f"    [muted]· {escape(n)}[/]")
    con.print("\n  [bold]metrics[/]")
    if f.metrics:
        con.print(f"    [ok]✓[/] {escape(f.metrics)}")
    elif f.metrics_local:
        con.print(f"    [read]◇[/] Prometheus on this machine at {escape(f.metrics_local)}")
    elif f.metrics_cloud:
        for store in f.metrics_cloud:
            con.print(f"    [read]☁[/] {escape(store['label'])}")
    elif f.metrics_problem:
        con.print(f"    [bad]✗[/] {escape(f.metrics_problem)}")
    elif f.clusters and not any(c.ok for c in f.clusters):
        con.print("    [muted]· looked for in the cluster, once one answers[/]")
    else:
        con.print("    [muted]· no Prometheus found: Sniffdog still works from the Kubernetes API (no error-rate or "
                  "latency checks, no forecasts)[/]")
    con.print("\n  [bold]models[/]")
    if f.chain:
        from .llm import borrowed

        whose = borrowed(f.chain[0])
        con.print(f"    [ok]✓[/] the agent uses [bold]{escape(f.chain[0])}[/]" + (f" [muted]({whose})[/]" if whose else "")
                  + (f" [muted](then {escape(', '.join(f.chain[1:]))})[/]" if len(f.chain) > 1 else ""))
    else:
        con.print("    [bad]✗[/] no model yet: the agent needs one (the brief, changes and fixes work without)")
    if f.keys:
        con.print(f"    [muted]· API keys for {escape(', '.join(f.keys))}[/]")
    for lm in f.local:
        con.print(f"    [read]◇[/] {escape(lm.server)} on this machine: "
                  f"{escape(', '.join(short_model(m) for m in lm.models[:4]))}"
                  + (f" [muted](+{len(lm.models) - 4})[/]" if len(lm.models) > 4 else ""))
    con.print("\n  [bold]team[/]")
    if f.team.get("ok"):
        con.print(f"    [ok]✓[/] @{escape(f.team['handle'])} on {escape(f.team['server'])}")
    elif f.team:
        con.print(f"    [bad]✗[/] {escape(f.team['server'])}: {escape(f.team.get('problem', '')[:120])}")
    for h in f.team_hints:
        state = " [ok](answers)[/]" if h.get("ok") else (" [bad](no answer)[/]" if h.get("ok") is False else "")
        con.print(f"    [read]◇[/] a team server in {escape(h['source'])}: {escape(h['server'])}{state}")
    if not f.team and not f.team_hints:
        con.print("    [muted]· solo (teams: Sniffdog Team, https://sniffdog.dev/pricing)[/]")
    if f.alertmanager:
        where = f"{f.team['server']}/api/integrations/alertmanager" if f.team.get("ok") else \
            "your team server's /api/integrations/alertmanager"
        con.print(f"\n  [bold]alerts[/]\n    [read]◇[/] Alertmanager {escape(f.alertmanager)} in the cluster: add a "
                  f"webhook receiver for {escape(where)} and incidents arrive as they fire")
    con.print()


# ── deciding and connecting ──────────────────────────────────────────────────

def _default_file() -> str:
    return (os.getenv("KUBECONFIG") or "").split(os.pathsep)[0] or str(Path.home() / ".kube" / "config")


def choose_cluster(con, f: C.Found, ask: bool) -> str:
    """Returns a sentence about what changed, or ''."""
    current = next((c for c in f.clusters if c.current), None)
    reachable = [c for c in f.clusters if c.ok]
    if current is not None and current.ok and len(reachable) == 1 and not f.cloud:
        return ""  # nothing to choose
    if not f.clusters and not f.cloud:
        return ""
    options: list[tuple[Any, str]] = []
    for c in reachable:
        options.append((("ctx", c), f"✓ {c.context}   {c.version}" + ("   (in use)" if c.current else "")))
    for cc in f.cloud:
        options.append((("cloud", cc), f"☁ add {cc.cloud}/{cc.name} ({cc.where}) to your kubeconfig"))
    for c in f.clusters:
        if not c.ok:
            options.append((("ctx", c), f"· {c.context}   (not asked yet)" if c.ok is None else f"✗ {c.context}   (did not answer)"))
    if len(options) > SHOWN:  # a list longer than the screen helps nobody
        options = [*options[:SHOWN], (("name", None), f"another one of the {len(f.clusters) + len(f.cloud)}, by name")]
    options.append((("keep", None), "keep as it is"))
    default = ("ctx", current) if current is not None and current.ok else (
        ("ctx", reachable[0]) if reachable else ("keep", None))
    choice = pick("Which cluster should Sniffdog use?", options, default) if ask else default
    if choice and choice[0] == "name":
        name = by_name([c.context for c in f.clusters])
        choice = ("ctx", next((c for c in f.clusters if c.context == name), None))
        if choice[1] is None:
            return ""
    if not choice or choice[0] == "keep":
        return ""
    kind, item = choice
    if kind == "cloud":
        return _fetch_cloud(con, item)
    c: C.Cluster = item
    if c.current:
        return ""
    if problem := C.choose(c.context, c.file):
        return escape(problem)
    return f"Sniffdog now uses cluster [bold]{escape(c.context)}[/] (your kubectl context is unchanged)"


def _fetch_cloud(con, cc: C.CloudCluster) -> str:
    con.print(f"  [muted]running[/] {escape(' '.join(cc.command))}")
    from backend.harness import kube, programs

    exe = programs.find(cc.command[0]) or cc.command[0]
    files = list(dict.fromkeys([_default_file(), kube.default_file()]))  # it may write to the one in use or to the default
    before = {f: kube.file_context(f) for f in files}
    try:
        r = programs.run([exe, *cc.command[1:]], 120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        why = "gave no answer in 2 minutes" if isinstance(exc, subprocess.TimeoutExpired) else f"could not be started: {exc.strerror}"
        con.print(f"  [bad]✗[/] {escape(cc.command[0])} {escape(why)}. Run the line above yourself, then `sniffdog connect` again.")
        return ""
    if r.returncode != 0:
        con.print(f"  [bad]✗[/] {escape((r.stderr or r.stdout).strip()[-300:])}")
        return ""
    file = next((f for f in files if kube.file_context(f) not in ("", before[f])), "")
    if not file:
        return f"added {cc.cloud}/{escape(cc.name)} to your kubeconfig; to use it, run `sniffdog connect` again and choose it"
    if problem := C.choose(kube.file_context(file), file):
        return f"added {cc.cloud}/{escape(cc.name)} to your kubeconfig; {escape(problem)}"
    st = kube.cluster_status()
    if st.ok:
        return f"added [bold]{cc.cloud}/{escape(cc.name)}[/] to your kubeconfig, and it answers ({escape(st.version)})"
    return f"added {cc.cloud}/{escape(cc.name)} to your kubeconfig, but it does not answer yet: {escape(st.problem)}"


def choose_model(con, f: C.Found, ask: bool) -> str:
    from . import llm

    locals_ = [(lm, m) for lm in f.local for m in lm.models]
    in_chain = any(s.startswith("local:") for s in f.chain)
    if f.chain and (not locals_ or in_chain):
        return ""
    options: list[tuple[Any, str]] = []
    for lm, m in locals_:
        tag = "  (Sniffdog's own model)" if "bloodhound" in m.lower() else ""
        verb = "add" if f.chain else "use"
        options.append((("local", lm, m), f"{verb} {short_model(m)} on {lm.server}{tag}"
                        + ("  as a fallback when the API is down" if f.chain else "  (your questions stay on this machine)")))
    if not f.chain:
        options.append((("key", None, None), "paste an API key (Anthropic, OpenAI, Groq, Google, OpenRouter)"))
    options.append((("skip", None, None), "not now"))
    best = next((o[0] for o in options if o[0][0] == "local" and "bloodhound" in o[0][2].lower()), None)
    if ask:  # suggested: Sniffdog's own model, else (with nothing yet) the first one found, else nothing
        default = best or (options[0][0] if not f.chain else ("skip", None, None))
        choice = pick("Connect a model?" if not f.chain else "Add a model on this machine?", options, default)
    else:  # --yes: a local model only when there is no model at all (a key is never pasted unasked)
        choice = best or (options[0][0] if not f.chain and locals_ else ("skip", None, None))
    if not choice or choice[0] == "skip":
        return ""
    if choice[0] == "key":
        from . import cli, setup_cli

        if not cli._can_prompt() and not cli._msys_terminal(sys.stdin):  # it would wait for a key nobody can type
            con.print("  No model yet. Run [accent]sniffdog setup[/] in a terminal, or pass the key to "
                      "[accent]sniffdog setup --key-stdin[/].")
            return ""
        return "model connected" if setup_cli.guided(llm.KeyStore(), llm.LLMConfig.load()) else ""
    _, lm, model = choice
    cfg = llm.LLMConfig.load()
    spec = f"local:{model}"
    base = [s for s in (cfg.chain or f.chain) if not s.startswith("local:")]
    cfg.chain = [*base, spec] if base else [spec]
    cfg.local_url = lm.url
    cfg.save()
    llm._LOCAL.clear()
    measured = _measure(con, spec)
    return (f"the agent uses [bold]{escape(model)}[/] on {escape(lm.server)}" if not base else
            f"[bold]{escape(model)}[/] on {escape(lm.server)} is the fallback when the API is down") + measured


def _measure(con, spec: str) -> str:
    """A quick tool-call check of a model just connected (toolcheck.py); '' when it cannot be run."""
    from . import toolcheck

    try:
        from .agent import make_model

        with con.status(f"checking how {spec} calls Sniffdog's tools..."):
            report = toolcheck.probe(make_model(spec), spec)
    except Exception:  # noqa: BLE001 - connecting never fails over a measurement
        return ""
    style = "ok" if report["ok"] == report["of"] else "warn"
    return f" · [{style}]{escape(toolcheck.summary(report))}[/]"


def choose_metrics(con, f: C.Found, ask: bool) -> str:
    from backend.harness import prometheus, stores

    from .cli import _can_prompt

    kept, ask, reached = C._store_of(C.saved()), ask and _can_prompt(), any(c.ok for c in f.clusters)
    configured = os.getenv("SNIFFDOG_PROMETHEUS_URL", "")
    inside = prometheus.candidates() if ask and reached and not configured else []
    if f.metrics and not (ask and (kept or len(inside) > 1)) or not (f.metrics or f.metrics_local or reached):
        return ""
    used = next((s for s in inside if s == prometheus._as_service(prometheus.recall())), inside[0] if inside else None)
    if ask and any(w in f.metrics_problem for w in ("several tenants", "does not trust")) and (said := _measure_at(con, configured or used or "")):
        return said
    found: list = [(s, "OpenShift's own, with the login you have there" if s.kind == "OpenShift" else
                    f"{'' if s.kind == 'Prometheus' else s.kind + ' '}{s.where}, in the cluster") for s in inside]
    found += [(s["url"], s["label"]) for s in f.metrics_cloud]
    if f.metrics_local:
        found.append((f.metrics_local, f"the Prometheus on this machine ({f.metrics_local})"))
    if not ask:
        return next((said for url, _ in found if (said := _measure_at(con, url, quiet=True))), "")
    if configured:
        found.insert(0, (configured, stores.name(configured) or stores.address(configured)))
    where = pick("Where are this cluster's metrics?", [*found, ("else", "at another address"), ("", "in the cluster" if kept else "nowhere yet")],
                 used or (found[0][0] if found else ""))
    if f.metrics and where and where == (configured or used):
        if where == used:
            prometheus.remember(used, by="person")  # from now on no other one takes its place
        return ""
    if not where:
        if kept:
            C.keep_metrics(None)
            C.measure_there({})
        return "metrics from the cluster, if it has any" if kept else ""
    if where == "else":
        where = C.tidy_address(typer.prompt("Address (as in Grafana's data source)"))
    return _measure_at(con, where) if where else ""


def _measure_at(con, where, quiet: bool = False) -> str:
    """Try these metrics (an address, a Service in the cluster, or "" for what is found there), ask for the login, tenant or
    certificate they want, and keep what worked."""
    from backend.harness import prometheus, stores

    inside, used_before = where if isinstance(where, prometheus.PromService) else None, prometheus.recall()
    url, login = ("", None) if inside else stores.split_login(where)
    store: dict = {"url": url}

    def may_go() -> bool:
        """Before a login goes to this address: everybody on the way can read it when that is plain http."""
        if stores.in_the_open(url) and not store.get("open"):
            store["open"] = not quiet and typer.confirm("This address is plain http, so others can read the login on the way. Send it anyway?",
                                                        default=False)
            C.fine_in_the_open(url, store["open"])
        return not stores.in_the_open(url) or store["open"]

    if login and not may_go():
        return ""
    can_keep, before = login is None or C.keep_login(url, login), C.metrics_settings()
    if inside:  # somebody chose it: only now does it get what is sent along with every question
        prometheus.remember(inside, by="person")
    for _ in range(5):
        C.measure_there(store, chosen=not quiet)
        with con.status("[muted]asking them…[/]", spinner="dots"):
            endpoint = prometheus.find_prometheus()
            said = prometheus.trouble(endpoint) if endpoint else prometheus.why_none()
        if said is None:
            C.keep_metrics(store if any(store.values()) else None)
            if not can_keep:
                con.print("  [warn]This machine's keychain can't keep the login.[/] [muted]Set SNIFFDOG_PROMETHEUS_USER and "
                          "SNIFFDOG_PROMETHEUS_PASSWORD, or SNIFFDOG_PROMETHEUS_TOKEN, for the next commands.[/]")
            return f"metrics from {escape(endpoint.label)}"
        if quiet:
            break
        if url and any(w in said[0] for w in ("asks for a login", "login for")) and not may_go():
            break
        if "was not sent" in said[0]:  # one that was there already: now it may go
            continue
        if url and "asks for a login" in said[0]:
            if login:
                con.print("  [warn]That login was not accepted.[/]")
            user = typer.prompt("User (leave empty if you have only a token)", default="", show_default=False).strip()
            secret = typer.prompt("Password or token", hide_input=True).strip()
            login = {"user": user, "password": secret} if user else {"token": secret}
            can_keep = C.keep_login(url, login)
        elif "several tenants" in said[0]:
            place = inside.where if inside else endpoint.label if endpoint else "this place"
            store["headers"] = "X-Scope-OrgID=" + typer.prompt(f"The metrics at {place} belong to several tenants. Yours").strip()
        elif "does not trust" in said[0]:
            store["ca"] = typer.prompt("Its certificate is not trusted here. File with the one it is signed with (PEM)").strip().strip('"')
        else:
            con.print(f"  [warn]{escape(said[0])}[/] [muted]{escape(said[1])}[/]")
            break
    if login:  # what was not accepted is not kept
        C.keep_login(url, None)
    if url:
        C.fine_in_the_open(url, False)
    if inside:
        prometheus.remember(used_before)
    C.put_back(before)
    return ""


def choose_team(con, f: C.Found, ask: bool) -> str:
    if f.team or not ask:
        return ""
    joinable = [h for h in f.team_hints if str(h.get("server", "")).startswith("http")]
    if not joinable:
        return ""
    h = joinable[0]
    what = pick(f"Join the team server in {h['source']}?", [("join", "yes: I have an invite (sdi_...)"),
                                                            ("no", "not now")], "join")
    if what != "join":
        return ""
    from . import addons

    if addons.team() is None:
        con.print(f"  [muted]{escape(addons.NO_TEAM)}[/]")
        return ""
    invite = typer.prompt("Paste your invite", hide_input=True).strip()
    try:
        me = addons.need().join(invite, welcome=False)
    except ValueError as e:
        con.print(f"  [bad]✗[/] {escape(str(e))}")
        return ""
    return f"you are [bold]@{escape(me['handle'])}[/] on {escape(me.get('team') or me.get('server', ''))}"


NOTHING = ["no cluster"]  # what a first run answers when there is none to connect


def run(*, ask: bool = True, cloud: bool = True, first_run: bool = False) -> list[str]:
    con = kit.console()
    if first_run:
        con.print("\n  [accent]sniffdog[/]  [muted]know whether a fix worked[/]")
        con.print("  [muted]First, a look at what this machine can reach (a few seconds).[/]")
    with con.status("[muted]looking for clusters, metrics, models and your team…[/]", spinner="dots"):
        f = C.discover(cloud=cloud)
    if first_run and not f.clusters and not f.cloud:  # nothing to look at yet: a key would be asked for nothing
        con.print("\n  [bold]No Kubernetes cluster found on this machine.[/]")
        for n in f.cloud_notes:
            con.print(f"    [muted]· {escape(n)}[/]")
        return NOTHING
    done = []
    steps = (choose_cluster, choose_model, choose_metrics, choose_team)
    if first_run:  # a model is asked for when a question needs one: first there is something to see
        steps = (choose_cluster, choose_metrics, choose_team)
        if not f.cloud and not any(c.ok for c in f.clusters):
            if len(f.clusters) > 1:  # with only one, what stands in the way was just said
                con.print()
                _clusters(con, f.clusters)
            return done
    render(con, f)
    for step in steps:
        try:
            said = step(con, f, ask)
        except (KeyboardInterrupt, EOFError):
            said = ""
        if said:
            done.append(said)
            con.print(f"  [ok]✓[/] {said}")
    C.save(ran_at=time.time())
    if not done:
        con.print("  [muted]nothing to change.[/]" if not first_run else "")
    return done


def connect_cmd(yes: bool = typer.Option(False, "--yes", "-y", help="connect the recommended choices, ask nothing"),
                no_cloud: bool = typer.Option(False, "--no-cloud", help="do not ask the AWS, Google or Azure CLIs"),
                as_json: bool = typer.Option(False, "--json", help="what was found, as data")):
    """Find the clusters, metrics, models and team this machine can reach, and connect them."""
    if as_json:
        typer.echo(json.dumps(C.discover(cloud=not no_cloud).to_dict(), indent=2, default=str))
        return
    run(ask=not yes, cloud=not no_cloud)
    from backend.harness import kube

    if kube.cluster_status(fresh=False).ok:
        kit.console().print("  [muted]next:[/] [accent]sniffdog[/] [muted]looks at your cluster ·[/] [accent]sniffdog "
                            "doctor[/] [muted]checks everything in depth[/]\n")
        return
    kit.console().print("  [muted]No cluster answers yet. Once[/] [accent]kubectl get nodes[/] [muted]lists its nodes, run[/] "
                        "[accent]sniffdog[/][muted]. Until then,[/] [accent]sniffdog demo[/] [muted]shows a recorded incident.[/]\n")
    raise typer.Exit(1)
