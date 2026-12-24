"""`sniffdog setup`: paste an API key and it is checked with a real call; the provider is worked out from the key."""

from __future__ import annotations

import sys
from typing import Optional

import typer
from rich.markup import escape
from rich.table import Table

from . import llm


def _console():
    from .cli import console

    return console


def _where_label(store: llm.KeyStore, provider: str) -> str:
    where = store.where(provider)
    if where is None:
        return "[bad]no key[/]"
    return {"keychain": "keychain"}.get(where, where)


def _store_label(store: llm.KeyStore) -> str:
    return "your OS keychain" if store.keyring is not None else f"a private file ({store.file})"


def _chain(cfg: llm.LLMConfig) -> list[str]:
    """The models the agent will really use, including a key that is only in the environment."""
    import os

    return llm.effective_chain(os.environ, cfg)


def _say_gap(con, cfg: llm.LLMConfig) -> None:
    """A budget that can't stop one of the models is said when it is set, not after the bill."""
    meter = llm.make_meter(cfg)
    meter.chain = _chain(cfg)
    if gap := meter.gap():
        con.print(f"[change]▲[/] {escape(gap)}", soft_wrap=True)


def _show(store: llm.KeyStore, cfg: llm.LLMConfig) -> None:
    con = _console()
    budget = (f"[muted]session budget: {f'${cfg.budget_usd:.2f}' if cfg.budget_usd else 'no limit'}"
              + (f" · your prices: {', '.join(f'{m} ${v[0]:g}/${v[1]:g}' for m, v in cfg.prices.items())}"
                 if cfg.prices else "") + "[/]")
    chain = _chain(cfg)
    if not chain:
        con.print("No models yet. Run [accent]sniffdog setup[/] to add one.")
        con.print(budget)
        return
    t = Table(box=None, show_header=True, header_style="muted", pad_edge=False)
    t.add_column("")
    t.add_column("model")
    t.add_column("key")
    for i, spec in enumerate(chain):
        t.add_row("primary" if i == 0 else f"fallback {i}", escape(spec), _where_label(store, spec.split(":")[0]))
    con.print(t)
    con.print(budget)
    _say_gap(con, cfg)
    show_thinking(cfg)


def show_thinking(cfg: llm.LLMConfig) -> None:
    """The thinking and effort choice, and what each model in the chain will actually do with it."""
    import os

    from . import thinking

    con = _console()
    mode, effort = thinking.choice(os.environ, cfg)
    over = [v for v in ("SNIFFDOG_AGENT_THINKING", "SNIFFDOG_AGENT_EFFORT") if os.environ.get(v, "").strip()]
    con.print(f"thinking: {thinking.MODES[mode]} · effort: {thinking.EFFORTS[effort]}"
              + (f" [muted](set by {', '.join(over)})[/]" if over else ""))
    for line in thinking.describe(_chain(cfg), mode, effort):
        con.print(f"  [muted]{escape(line)}[/]")
    con.print("[muted]change it: sniffdog setup --thinking default|off|between|adaptive --effort default|low|medium|"
              "high|xhigh|max, or /thinking in the chat[/]")


def choose_thinking(cfg: llm.LLMConfig) -> bool:
    """Arrow-key choice of thinking, then effort, saved for the whole chain. False when nothing was chosen."""
    from . import thinking
    from .connect_cli import pick

    mode = pick("Thinking", [(k, f"{v} · {thinking.MODE_HELP[k]}") for k, v in thinking.MODES.items()],
                cfg.thinking or "default")
    if mode is None:
        return False
    effort = pick("Effort", [(k, v + (" · the provider decides" if k == "default" else ""))
                             for k, v in thinking.EFFORTS.items()], cfg.effort)
    if effort is None:
        return False
    cfg.thinking, cfg.effort = mode, effort
    cfg.save()
    show_thinking(cfg)
    return True


def _check(store: llm.KeyStore, cfg: llm.LLMConfig) -> bool:
    con = _console()
    chain = _chain(cfg)
    if not chain:
        con.print("No models to check. Run [accent]sniffdog setup[/] first.")
        return False
    all_ok = True
    for spec in chain:
        provider, _, model = spec.partition(":")
        key = store.get(provider) if provider in llm.PROVIDERS else None
        if provider in llm.PROVIDERS and not key:
            con.print(f"  [bad]✗[/] {escape(spec)}  [muted]no key - run `sniffdog setup --provider {provider}`[/]")
            all_ok = False
            continue
        if provider not in llm.PROVIDERS:
            con.print(f"  [muted]·[/] {escape(spec)}  [muted]not checked (no key needed)[/]")
            continue
        r = llm.check_key(provider, key, model=model)
        if r.ok:
            con.print(f"  [ok]✓[/] {escape(spec)}  [muted]{r.models} models · {escape(r.detail)}[/]")
        else:
            all_ok = False
            con.print(f"  [bad]✗[/] {escape(spec)}  {escape(r.advice)}  [muted]({escape(r.detail)})[/]")
    return all_ok


def _pick_provider() -> str:
    con = _console()
    ids = list(llm.PROVIDERS)
    t = Table(box=None, show_header=False, pad_edge=False)
    t.add_column(style="accent", justify="right")
    t.add_column()
    t.add_column(style="muted")
    for i, pid in enumerate(ids, 1):
        p = llm.PROVIDERS[pid]
        t.add_row(str(i), p.name, p.note)
    con.print(t)
    while True:
        raw = typer.prompt("Provider", default="1").strip().lower()
        if raw.isdigit() and 1 <= int(raw) <= len(ids):
            return ids[int(raw) - 1]
        if raw in llm.PROVIDERS:
            return raw
        con.print(f"  [bad]pick 1-{len(ids)}[/]")


def _try_key(store: llm.KeyStore, cfg: llm.LLMConfig, provider: str, key: str, model: Optional[str]) -> bool:
    """Check a key with a real call; when it works, keep it and put its model on the chain."""
    con = _console()
    p = llm.PROVIDERS[provider]
    chosen = model or p.default_model
    con.print(f"  [muted]checking the {p.name} key…[/]")
    r = llm.check_key(provider, key, model=chosen)
    if not r.ok:
        con.print(f"  [bad]✗[/] {escape(r.advice)}  [muted]({escape(r.detail)})[/]")
        return False
    con.print(f"  [ok]✓[/] {p.name} key works · {r.models} models · {escape(r.detail)}")
    from . import telemetry

    telemetry.event("model_connected", provider=provider)
    store.set(provider, key)
    spec = f"{provider}:{chosen}"
    cfg.chain = [s for s in cfg.chain if s.split(":")[0] != provider] + [spec]
    cfg.save()
    if cfg.chain[0] == spec:
        con.print(f"  saved to {_store_label(store)} · [bold]{escape(spec)}[/] is your model")
    else:
        con.print(f"  saved to {_store_label(store)} · [bold]{escape(spec)}[/] is a fallback, used when "
                  f"{escape(cfg.chain[0])} is unavailable")
    return True


def _where_to_get_one() -> Table:
    t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    t.add_column(style="accent", no_wrap=True)
    t.add_column(no_wrap=True)
    t.add_column(style="muted")
    for p in llm.PROVIDERS.values():
        t.add_row(p.name.split(" (")[0], p.keys_url.removeprefix("https://"), p.note)
    return t


def guided(store: llm.KeyStore, cfg: llm.LLMConfig, model: Optional[str] = None) -> bool:
    """One question: the key. Whose it is comes from the key itself; the model is that provider's recommended one."""
    con = _console()
    con.print("Paste an API key from any of these. It is checked with one real call and kept in "
              f"{_store_label(store)}, never in a config file.\n")
    con.print(_where_to_get_one())
    con.print()
    while True:
        key = typer.prompt("API key", hide_input=True).strip()
        provider = llm.detect_provider(key)
        if provider is None:
            con.print("  [muted]That key doesn't say which provider it is for.[/]")
            provider = _pick_provider()
        if _try_key(store, cfg, provider, key, model):
            return True
        if not typer.confirm("Try a different key?", default=True):
            return False


def setup(
    provider: Optional[str] = typer.Option(None, help="anthropic, openai, groq, google, openrouter or opencode "
                                                      "(worked out from the key when omitted)"),
    model: Optional[str] = typer.Option(None, help="model for that provider (default: its recommended cheap one)"),
    key_stdin: bool = typer.Option(False, "--key-stdin", help="read the key from stdin (CI, scripts)"),
    check: bool = typer.Option(False, "--check", help="test every key in the chain with a real call"),
    show: bool = typer.Option(False, "--show", help="show the chain and where each key lives"),
    remove: Optional[str] = typer.Option(None, "--remove", help="forget a provider's key and drop it from the chain"),
    budget: Optional[float] = typer.Option(None, "--budget", help="stop a session once it has cost this many USD "
                                                                  "(0 = no limit)"),
    price: Optional[str] = typer.Option(None, "--price", help="set a model's price per 1M tokens: "
                                                              "MODEL=INPUT,OUTPUT (e.g. openai/gpt-oss-120b=0,0)"),
    slack: bool = typer.Option(False, "--slack", help="connect Slack: the brief and every change in a channel, with "
                                                      "Keep / Undo / Approve buttons"),
    approver: Optional[list[str]] = typer.Option(None, "--approver", help="with --slack: who else may approve tests and keep changes "
                                                                          "from there: a Slack username or member ID (repeatable), me, "
                                                                          "everyone, or nobody to start over"),
    thinking_mode: Optional[str] = typer.Option(None, "--thinking", help="default (each model's own), off, between "
                                                                         "(thinks between tool calls) or adaptive"),
    effort: Optional[str] = typer.Option(None, "--effort", help="default, low, medium, high, xhigh or max"),
):
    """Connect a model: paste an API key and see it answer. Run it again to add a fallback for when one is down."""
    con = _console()
    if slack or approver:
        return setup_slack(approver)
    store, cfg = llm.KeyStore(), llm.LLMConfig.load()
    if thinking_mode is not None or effort is not None:
        from . import thinking

        m = thinking.mode(thinking_mode) if thinking_mode is not None else cfg.thinking
        e = thinking.effort_level(effort) if effort is not None else cfg.effort
        if m is None or e is None:
            con.print(f"[bad]not a choice[/]: {escape(thinking.CHOICES)}")
            raise typer.Exit(2)
        cfg.thinking, cfg.effort = m, e
        cfg.save()
        show_thinking(cfg)
        return
    if budget is not None:
        cfg.budget_usd = budget if budget > 0 else None
        cfg.save()
        con.print(f"Session budget: {f'${budget:.2f}' if budget > 0 else 'no limit'}.")
        _say_gap(con, cfg)
        return
    if price is not None:
        model_name, _, nums = price.partition("=")
        try:
            inp, out = (float(x) for x in nums.split(","))
        except ValueError:
            con.print("[bad]use --price MODEL=INPUT,OUTPUT[/] (USD per 1M tokens), e.g. openai/gpt-oss-120b=0.15,0.60")
            raise typer.Exit(2) from None
        cfg.prices[model_name.strip()] = [inp, out]
        cfg.save()
        con.print(f"{escape(model_name.strip())}: ${inp:g} in / ${out:g} out per 1M tokens.")
        return
    if show:
        _show(store, cfg)
        return
    if check:
        raise typer.Exit(0 if _check(store, cfg) else 1)
    if remove:
        known, used = llm.PROVIDERS.get(remove), any(s.split(":")[0] == remove for s in cfg.chain)
        borrowed = known.variable() if known else ""
        kept = store.kept(remove)
        store.delete(remove)
        cfg.chain = [s for s in cfg.chain if s.split(":")[0] != remove]
        cfg.save()
        con.print(f"Removed {escape(remove)}." if kept or used else f"Nothing to remove: Sniffdog has kept nothing for {escape(remove)}.")
        if borrowed:
            con.print(f"[change]▲[/] {borrowed} is still set in your environment, and Sniffdog uses a key it finds there. Unset it, or put "
                      "another provider first.")
        _show(store, cfg)
        return
    if provider and provider not in llm.PROVIDERS:
        con.print(f"[bad]unknown provider {escape(provider)}[/]; use one of: {', '.join(llm.PROVIDERS)}")
        raise typer.Exit(2)
    if key_stdin:  # scripts: one key on stdin, no questions
        key = sys.stdin.readline().strip()
        provider = provider or llm.detect_provider(key)
        if provider is None:
            con.print("[bad]that key doesn't say which provider it is for[/]; add --provider "
                      f"({', '.join(llm.PROVIDERS)})")
            raise typer.Exit(2)
        ok = _try_key(store, cfg, provider, key, model)
    elif provider:  # a named provider: just its key
        p = llm.PROVIDERS[provider]
        con.print(f"  [muted]get a key at {p.keys_url}[/]")
        ok = False
        while not ok:
            ok = _try_key(store, cfg, provider, typer.prompt(f"{p.name} API key", hide_input=True).strip(), model)
            if not ok and not typer.confirm("Try a different key?", default=True):
                break
    else:
        con.print("[accent]sniffdog[/] · model setup\n")
        if cfg.chain:
            _show(store, cfg)
            con.print("\n[muted]Adding another key makes it a fallback for when the first is down.[/]\n")
        ok = guided(store, cfg, model)
        if ok:
            con.print()
            choose_thinking(cfg)  # Enter twice keeps the defaults
    if not ok:
        raise typer.Exit(1)
    con.print(f"\n[ok]Ready.[/] {' → '.join(escape(s) for s in cfg.chain)}")
    con.print("[muted]Next: `sniffdog` opens the agent · `sniffdog doctor` checks the cluster and metrics[/]")

def setup_slack(approver: Optional[list[str]] = None) -> None:
    """Connect a Slack app (Socket Mode, so nothing needs a public address) and prove that it posts and that its buttons answer."""
    from .slack_setup import run

    run(approver)
