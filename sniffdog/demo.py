"""A recorded incident, for whoever has no cluster at hand: what broke, the fix, and what a test on a copy said about it.

Everything shown was measured on a test cluster (22 December 2026) and is drawn with the same cards a real one gets. Nothing is
read from this machine, no model is asked, and nothing is changed.
"""

from __future__ import annotations

from typing import Callable

BROKE = {
    "ref": "shop/checkout", "headline": "OOMKilled 5 times", "cause": "OOMKilled", "still_dying": True,
    "message": "back-off 20s restarting failed container=app", "change": {},
    "next_note": "it keeps a 190 MB cache in a pod that may use 256Mi, and dies when the rush comes",
    "next_step": "",
}
PROVEN = {
    "submission_id": "sub_67e825794f79", "agent": "sniffdog", "words": "proven", "outcome": "confirmed", "metric": "memory_usage",
    "sentence": "Proven: memory use fell 69.5% against an unchanged copy (95% interval 59.6% to 79.3%). Promoted to production.",
    "effect_pct": 69.5, "ci_pct": [59.6, 79.3], "direction": "down", "evidence": "causal", "production_touched": True,
    "promotion": "applied", "guardrails": {"checked": ["error_rate", "p99_latency", "restart_count"], "unchecked": []},
}
OTHERS = (
    ("bad", "✗", "shop/payments", "Made things worse",
     "errors rose to 38.5% on the copy, and the test stopped by itself. Production never had it."),
    ("change", "~", "shop/catalog", "Not proven",
     "memory did not move against the unchanged copy. Nobody had to find that out in production."),
)


def play(con, wait: Callable[[], bool] = lambda: True) -> None:
    """``wait`` is asked between the parts; False stops."""
    from . import looks
    from .ui import verdict_card

    def part(title: str) -> None:
        con.print(f"\n  [bold]{title}[/]\n")

    con.print("\n  [muted]A recording from a test cluster. Nothing here touches your machine.[/]")
    part("1  What broke")
    looks.card(con, looks.of_casualty(BROKE))
    if not wait():
        return
    part("2  The fix, tested before anyone ships it")
    con.print("  CACHE_MB 190 → 48, on a copy of checkout that takes the same live traffic as an unchanged copy.\n")
    con.print(verdict_card(PROVEN))
    if not wait():
        return
    part("3  Two other changes, tested the same day")
    for style, mark, ref, words, why in OTHERS:
        con.print(f"  [{style}]{mark}[/] [bold]{ref}[/]  {words}")
        con.print(f"    [muted]{why}[/]")
    con.print("\n  [bold]On your own cluster[/]")
    con.print("    [accent]sniffdog connect[/]   finds the clusters this machine can reach")
    con.print("    [muted]No cluster? `kind create cluster` makes one, and `sniffdog` then offers a practice incident.[/]\n")


def run() -> None:
    from . import cli, kit

    con = kit.console()
    if not cli._can_prompt():
        return play(con)

    def wait() -> bool:
        try:
            return con.input("  [muted]⏎ next · q leaves[/] ").strip().lower() not in ("q", "quit", "exit")
        except (EOFError, KeyboardInterrupt):
            con.print()
            return False

    play(con, wait)
