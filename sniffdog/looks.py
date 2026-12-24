"""How Sniffdog looks in a terminal: colour says how things are, words say only what matters.

Shared by `sniffdog`, `sniffdog brief` and the other views, so that they read as one thing. Every colour comes with a sign,
for terminals and eyes without it.
"""

from __future__ import annotations

import os
import sys
import unicodedata

from rich.box import ROUNDED
from rich.console import Console, ConsoleDimensions, Group
from rich.padding import Padding
from rich.panel import Panel
from rich.segment import Segment
from rich.table import Table
from rich.text import Text

RED, AMBER, GREEN, INK = "#f87171", "#fbbf24", "#34d399", "#e2e8f0"
TONE = {"broken": (RED, "#3b1219", "●"), "at_risk": (AMBER, "#38270a", "▲"), "died": (AMBER, "#38270a", "●"),
        "ok": (GREEN, "#0c2a20", "✓"), "partly": ("#94a3b8", "#1e293b", "◐"), "unknown": ("#94a3b8", "#1e293b", "?")}
SHORT = {"control_plane": "Control plane", "nodes": "Nodes", "dns": "DNS", "network": "Network", "scheduling": "Scheduling",
         "storage": "Storage", "access": "Access", "rollouts": "Rollouts", "jobs": "Jobs"}
WIDE = 96  # wider than this, lines get hard to read


KEPT = "\n\t\u200c\u200d"  # the last two join letters and emoji


def clean(text: str) -> str:
    """Without the characters that steer a terminal or reorder text: a log line or a setting must not redraw the screen."""
    if text.isprintable():
        return text
    return "".join(ch for ch in text if ch in KEPT or unicodedata.category(ch) not in ("Cc", "Cf"))


def clean_all(data):
    """The same for every string in a JSON-like structure."""
    if isinstance(data, str):
        return clean(data)
    if isinstance(data, dict):
        return {k: clean_all(v) for k, v in data.items()}
    return [clean_all(v) for v in data] if isinstance(data, (list, tuple)) else data


WITHOUT_A_TERMINAL = 120


class SafeConsole(Console):
    """A console on which printed text can't act as terminal commands. Rich's own cursor movements still work."""

    def _dimensions(self) -> ConsoleDimensions:
        """A file, a pipeline or an agent's shell has no width. Rich then takes 80, which breaks every table into pieces. (Its input
        says nothing: Windows calls "no input" a terminal.)"""
        if self._width is None and not os.getenv("COLUMNS") and not any(
                s is not None and not s.closed and s.isatty() for s in (sys.__stdout__, sys.__stderr__)):
            return ConsoleDimensions(WITHOUT_A_TERMINAL, 25)
        return Console.size.fget(self)

    size = property(_dimensions, Console.size.fset)

    def render(self, renderable, options=None):
        for seg in super().render(renderable, options):
            if seg.control or seg.text.isprintable() or seg.text == "\n":
                yield seg
            else:
                yield Segment(clean(seg.text), seg.style)


def count(n: int, thing: str) -> str:
    return f"{n} {thing}" + ("" if n == 1 else "s")


def pill(text: str, tone: str) -> Text:
    """A coloured block. Its sign carries the meaning too, for terminals and eyes without the colour."""
    fg, bg, sign = TONE[tone]
    return Text(f" {sign} {text} ", style=f"bold {fg} on {bg}")


def areas(cluster: dict) -> dict[str, str]:
    """Each part of the cluster and how it is: the worst thing found in it, "unknown" where nothing could be checked, "partly"
    where something its checks need could not be read."""
    out, blind = {}, {n["area"] for n in cluster.get("not_checked") or [] if n.get("unread")}
    for area in SHORT:
        worst = {f["severity"] for f in cluster.get("findings") or [] if f["area"] == area}
        out[area] = ("broken" if "broken" in worst else "at_risk" if "at_risk" in worst
                     else "unknown" if not (cluster.get("checked") or {}).get(area) else "partly" if area in blind else "ok")
    return out


def unread(b: dict) -> list[str]:
    """The notes of a brief that say something could not be read."""
    return [n for n in b.get("notes") or [] if "no permission" in n]


def _width(con) -> int:
    return min(con.width - 2, WIDE)


def strip(con, b: dict) -> None:
    """The whole cluster at a glance."""
    row, used = Text("  "), 0
    blocks = [pill(SHORT[a], tone) for a, tone in areas(b.get("cluster") or {}).items()]
    blocks.append(pill("Workloads", "broken" if b.get("still_dying") else "died" if b.get("casualties")
                       else "unknown" if unread(b) else "ok"))
    for p in blocks:
        if used and used + len(p) + 1 > _width(con) - 2:
            con.print(row)
            con.print()
            row, used = Text("  "), 0
        row.append_text(p).append(" ")
        used += len(p) + 1
    con.print(row)


def _to_copy(command: str) -> str:
    from .connect import in_your_shell

    return in_your_shell(command)


def body(t: dict, everything: bool = False) -> Table:
    """Why, what follows, and what to do."""
    grid = Table.grid(padding=(0, 2), expand=True)
    grid.add_column(style="dim", no_wrap=True, width=4)
    grid.add_column(ratio=1, overflow="fold")  # a command that is cut short can't be run
    rows = []
    if t["why"]:
        rows.append(("why", Text(t["why"])))
    if t["also"]:
        more = f"  +{len(t['also']) - 1} more" if len(t["also"]) > 1 and not everything else ""
        rows.append(("so", Text.assemble("\n".join(t["also"] if everything else t["also"][:1]), (more, "dim"))))
    if t["next"] or t["command"]:
        what = Text(t["next"], style="bold")
        if t["command"]:
            what.append("\n" if t["next"] else "").append(f"$ {_to_copy(t['command'])}", style=f"not bold {GREEN}")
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


def _quote(message) -> str:
    """What a container or Kubernetes said, fit to show and to pass on: secrets masked, instructions to an AI taken out."""
    from backend.harness.model import sanitize_log_lines
    from backend.harness.redaction import redact_text

    return " ".join(sanitize_log_lines([redact_text(clean(str(message or "")))[0]], max_len=240)).strip()


def of_casualty(c: dict) -> dict:
    """Something that died, in the shape card() and line() draw."""
    ch = c.get("change") or {}
    words = ", ".join((ch.get("words") or [])[:3])
    said = _quote(c.get("message"))
    why = said or (words if ch.get("nothing") or not words else f"changed shortly before: {words}")
    return {"title": f"{c['ref']}: {c['headline']}", "why": why, "next": c.get("next_note") or "",
            "command": c.get("next_step") or "", "severity": "broken" if c["still_dying"] else "died", "also": [], "quoted": bool(said)}


def of_finding(f: dict) -> dict:
    """A cluster finding in the shape card() and line() draw."""
    return {"title": f["title"], "why": f["cause"], "next": f["next_step"], "command": f["command"], "severity": f["severity"],
            "also": [a["title"] for a in f["also"]]}
