"""How Sniffdog looks in a terminal: colour says how things are, words say only what matters.

Shared by `sniffdog`, `sniffdog brief` and the other views, so that they read as one thing. Every colour comes with a sign,
for terminals and eyes without it.
"""

from __future__ import annotations

from rich.box import ROUNDED
from rich.console import Group
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

RED, AMBER, GREEN, INK = "#f87171", "#fbbf24", "#34d399", "#e2e8f0"
TONE = {"broken": (RED, "#3b1219", "●"), "at_risk": (AMBER, "#38270a", "▲"), "died": (AMBER, "#38270a", "●"),
        "ok": (GREEN, "#0c2a20", "✓"), "unknown": ("#94a3b8", "#1e293b", "?")}
SHORT = {"control_plane": "Control plane", "nodes": "Nodes", "dns": "DNS", "network": "Network", "scheduling": "Scheduling",
         "storage": "Storage", "access": "Access", "rollouts": "Rollouts", "jobs": "Jobs"}
WIDE = 96  # wider than this, lines get hard to read


def pill(text: str, tone: str) -> Text:
    """A coloured block. Its sign carries the meaning too, for terminals and eyes without the colour."""
    fg, bg, sign = TONE[tone]
    return Text(f" {sign} {text} ", style=f"bold {fg} on {bg}")


def areas(cluster: dict) -> dict[str, str]:
    """Each part of the cluster and how it is: the worst thing found in it, "unknown" where nothing could be checked."""
    out = {}
    for area in SHORT:
        worst = {f["severity"] for f in cluster.get("findings") or [] if f["area"] == area}
        out[area] = ("broken" if "broken" in worst else "at_risk" if "at_risk" in worst
                     else "ok" if (cluster.get("checked") or {}).get(area) else "unknown")
    return out


def _width(con) -> int:
    return min(con.width - 2, WIDE)


def strip(con, b: dict) -> None:
    """The whole cluster at a glance."""
    row, used = Text("  "), 0
    blocks = [pill(SHORT[a], tone) for a, tone in areas(b.get("cluster") or {}).items()]
    blocks.append(pill("Workloads", "broken" if b.get("still_dying") else "died" if b.get("casualties") else "ok"))
    for p in blocks:
        if used and used + len(p) + 1 > _width(con) - 2:
            con.print(row)
            con.print()
            row, used = Text("  "), 0
        row.append_text(p).append(" ")
        used += len(p) + 1
    con.print(row)


def body(t: dict, everything: bool = False) -> Table:
    """Why, what follows, and what to do."""
    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(style="dim", no_wrap=True, width=4)
    grid.add_column(ratio=1)
    rows = []
    if t["why"]:
        rows.append(("why", Text(t["why"])))
    if t["also"]:
        more = f"  +{len(t['also']) - 1} more" if len(t["also"]) > 1 and not everything else ""
        rows.append(("so", Text.assemble("\n".join(t["also"] if everything else t["also"][:1]), (more, "dim"))))
    if t["next"] or t["command"]:
        what = Text(t["next"], style="bold")
        if t["command"]:
            what.append("\n" if t["next"] else "").append(f"$ {t['command']}", style=f"not bold {GREEN}")
        rows.append(("next", what))
    for i, (label, text) in enumerate(rows):
        if i:
            grid.add_row("", "")
        grid.add_row(label, text)
    return grid


def card(con, t: dict, everything: bool = False) -> None:
    """The one thing that matters."""
    fg, _, sign = TONE[t["severity"]]
    title, inside = Text(f" {sign} {t['title']} ", style=f"bold {fg}"), body(t, everything)
    if len(title) > _width(con) - 6:  # a border cuts a long title off: it goes inside, where it wraps
        title, inside = None, Group(Text(f"{sign} {t['title']}", style=f"bold {fg}"), "", inside)
    con.print(Padding(Panel(inside, title=title, title_align="left",
                            border_style=fg, box=ROUNDED, padding=(1, 2), width=_width(con)), (0, 0, 0, 1)))


def page(con, t: dict, facts: list[str]) -> None:
    """The same, for a pane that already has a frame: no box in a box."""
    fg, _, sign = TONE[t["severity"]]
    con.print(Text(f"{sign} {t['title']}", style=f"bold {fg}"))
    con.print()
    con.print(body(t, True))
    if facts:
        con.print(Text("\nwhat the cluster said", style="dim"))
        for f in facts:
            con.print(Text(f, style="dim"))


def line(con, t: dict) -> None:
    fg, _, sign = TONE[t["severity"]]
    con.print(Text.assemble(("   " + sign + " ", f"bold {fg}"), (t["title"], "")), overflow="ellipsis", no_wrap=True)


def keys(con, *pairs: tuple[str, str]) -> list[Text]:
    """What can be pressed, as many to a row as fit."""
    rows, used = [Text("  ")], 0
    for k, what in pairs:
        chip = Text.assemble((f" {k} ", f"bold #04130d on {GREEN}"), (f" {what}   ", "dim"))
        if used and used + len(chip) > con.width - 4:
            rows.append(Text("  "))
            used = 0
        rows[-1].append_text(chip)
        used += len(chip)
    return rows


def race(r: dict, width: int) -> list[Text]:
    """A running test: what both copies read so far, on one scale. Readings, never a verdict."""
    from backend.harness.casualties import BLOCKS
    from backend.harness.tune import UNITS

    points = r["points"]
    unit = UNITS.get(r["metric"], "")
    short = "%" if unit.startswith("%") else f" {unit}" if unit else ""
    room = max(8, min(40, width - 32))
    shown = points[-room:]
    top = max([p[side] for p in shown for side in ("fix", "same")] + [1e-9])
    rows = []
    for side, label, colour in (("fix", "with the fix", GREEN), ("same", "unchanged", "#94a3b8")):
        bars = "".join(BLOCKS[min(len(BLOCKS) - 1, int(max(p[side], 0) / top * (len(BLOCKS) - 1) + 0.5))] for p in shown)
        rows.append(Text.assemble((f"  {label:<13}", "dim"), (bars, f"not dim {colour}"),
                                  (f"  {shown[-1][side]:.3g}{short}", f"not dim bold {colour}")))
    what = r["metric"].replace("_", " ") + (" of the limit" if "limit" in unit else "")
    note = f"  {what} · not the verdict yet"
    return [*rows, Text(note[:width - 1], style="dim")]


def of_casualty(c: dict) -> dict:
    """Something that died, in the shape card() and line() draw."""
    ch = c.get("change") or {}
    words = ", ".join((ch.get("words") or [])[:3])
    why = c.get("message") or (words if ch.get("nothing") or not words else f"changed shortly before: {words}")
    return {"title": f"{c['ref']}: {c['headline']}", "why": why, "next": c.get("next_note") or "",
            "command": c.get("next_step") or "", "severity": "broken" if c["still_dying"] else "died", "also": []}


def of_finding(f: dict) -> dict:
    """A cluster finding in the shape card() and line() draw."""
    return {"title": f["title"], "why": f["cause"], "next": f["next_step"], "command": f["command"], "severity": f["severity"],
            "also": [a["title"] for a in f["also"]]}
