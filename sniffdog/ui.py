"""The terminal experience of ``sniffdog chat``: what you see while the agent works.

Kept apart from the agent loop so it can be tested with a recording console. Everything here is
presentation; nothing decides what runs.
"""

from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from typing import Callable

from rich.box import ROUNDED
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from . import feed, typing_ahead
from .looks import AMBER, GREEN, RED, WIDE, SafeConsole, clean, keys

# What approving a canary does to the cluster, said before the person approves it.
HOW_IT_RUNS = ("A workload that can be copied is tested on copies that take live traffic next to it, and the "
               "deployment itself is not changed until the fix is proven. One that cannot be copied is changed "
               "on some of its own pods first, or as a whole if it has only one, and put back if the prediction fails.")

ACCENT = "#10b981"  # the emerald of the product site

THEME = Theme({
    "accent": f"bold {ACCENT}",
    "muted": "dim",
    "read": "cyan",
    "change": "bold yellow",
    "ok": f"bold {ACCENT}",
    "bad": "bold red",
})

SLASH_COMMANDS = {
    "/help": "show this list",
    "/more": "the rest of the last answer",
    "/doctor": "check the model, the cluster, your permissions and the metrics again",
    "/memory": "what the agent remembers about your systems",
    "/remember": "/remember <note>: keep a fact for future sessions",
    "/forget": "/forget <id>: drop a note",
    "/fixes": "the fix tracker (what is proposed, running, confirmed)",
    "/fix": "/fix <id>: one fix, its proof and conversation",
    "/scorecard": "how each connected AI agent's fixes did against an unchanged copy",
    "/thinking": "how hard the model thinks (off, between steps, adaptive) and the effort; /thinking adaptive high",
    "/verdict": "/verdict <submission id>: one agent fix's verdict card",
    "/settings": "switch features on and off: suggestions, memory, thinking and more",
    "/clear": "clear the screen",
    "/exit": "leave (same as ctrl-d); the session is saved",
}

# the one tool that changes the cluster; everything else reads, plans or takes notes
CHANGES = {"run_canary", "test_change", "ship_change", "practice"}
# said after a yes: what is now happening, true of that action
STARTED = {"run_canary": "running the canary; it rolls back by itself if the prediction fails",
           "test_change": "testing it now", "ship_change": "applying it to the deployment now",
           "practice": "the practice incident is next"}
DOING = {"run_canary": "testing it", "test_change": "testing it", "ship_change": "applying it",
         "practice": "working on the practice incident"}
# shown the moment they start, because they run long or stop for a person
SHOWN_AT_ONCE = CHANGES | {"task"}


def call_line(name: str, args: dict) -> str:
    """A tool call as the command an SRE would have typed, so the transcript reads like their own shell."""
    a = {k: v for k, v in (args or {}).items() if v not in (None, "")}
    ns = a.get("namespace") or "default"
    if name == "k8s_get":
        line = f"kubectl get {a.get('kind', '?')} -n {ns}"
    elif name == "k8s_describe":
        line = f"kubectl describe {a.get('kind', '?')} {a.get('name', '?')} -n {ns}"
    elif name == "k8s_logs":
        line = (f"kubectl logs {a.get('pod', '?')} -n {ns}" + (" --previous" if a.get("previous") else "")
                + (f" --tail {a['tail']}" if "tail" in a else ""))
    elif name == "k8s_events":
        line = f"kubectl get events -n {ns}" + (f" ({a['name']})" if a.get("name") else "")
    elif name == "promql_query":
        line = f"promql {a.get('query', '')}"
    elif name == "list_incidents":
        line = "past incidents"
    elif name == "list_fixes":
        line = " ".join(["fixes", *(f"{k}={v}" for k, v in a.items())])
    elif name == "show_fix":
        line = f"fix {a.get('contract_id', '?')}"
    elif name == "plan_fixes":
        line = "plan fixes from runbooks and past fixes"
    elif name == "dry_run_fix":
        line = f"dry-run {a.get('contract_id', '?')}"
    elif name == "run_canary":
        line = f"run canary {a.get('contract_id', '?')}"
    elif name == "propose_change":
        what = ", ".join([*(f"{k}={v}" for k, v in (a.get("env") or {}).items()),
                          *([f"image {a['image']}"] if a.get("image") else []),
                          *(f"{k} {a[k]}" for k in ("memory_limit", "cpu_limit") if a.get(k)),
                          *(k for k in ("command", "command_args", "probes", "scheduling", "strategy", "service", "configmap",
                                        "network_policy", "quota") if a.get(k) is not None),
                          *(["roll back"] if a.get("rollback") else [])])
        line = f"propose {ns}/{a.get('deployment', '?')}: {what}"
    elif name == "test_change":
        line = f"test {a.get('submission_id', '?')}"
    elif name == "ship_change":
        line = f"ship {a.get('submission_id', '?')}"
    elif name == "practice":
        line = "remove the practice incident" if str(a.get("action", "")).lower() == "stop" else "set up a practice incident"
    elif name == "report_incident":
        line = f"record incident {ns}/{a.get('deployment', '?')} ({a.get('failure_type', '?')})"
    elif name == "comment_on_fix":
        line = f"comment on {a.get('contract_id', '?')}"
    elif name == "referee_scorecard":
        line = "scorecard"
    elif name == "what_died":
        line = f"sniffdog brief --since {a.get('hours', 24):g}h" + (f" -n {a['namespace']}" if a.get("namespace") else "")
    elif name == "can_i_leave":
        line = "sniffdog bye" + (f" --until {a['until']}" if a.get("until") else "")
    elif name == "what_changed":
        line = f"sniffdog brief --timeline --since {a.get('hours', 12):g}h" + (f" -n {a['namespace']}" if a.get("namespace") else "")
    elif name == "remember":
        line = "remember " + re.sub(r"\s+", " ", str(a.get("note", "")))
    elif name == "recall":
        line = f"notes about {a.get('query', '')}"
    elif name == "backtest":
        line = f"backtest {ns}/{a.get('deployment', '?')} at a {a.get('memory_limit', '?')} memory limit"
    elif name == "was_it_me":
        line = f"did the last rollout of {ns}/{a.get('deployment', '?')} cause this"
    elif name == "check_cluster":
        line = "check the cluster" + (f": {str(a['area']).replace('_', ' ')}" if a.get("area") else "")
    elif name == "task":
        line = "investigate " + re.sub(r"\s+", " ", str(a.get("description", "")))
    else:
        line = " ".join([name.replace("_", " "), *(f"{k}={v}" for k, v in a.items() if k not in ("body", "description"))])
    line = line.strip()
    return line if len(line) <= 110 else line[:109] + "…"


def _data(text: str):
    try:
        return json.loads(text)
    except ValueError:  # not data, or cut off
        return None


def _in_words(name: str, text: str) -> str:
    """What a tool's data says, for a person: its sentence if it has one, else what it found."""
    data = _data(text)
    if isinstance(data, list):
        return f"{len(data)} found" if data else "none"
    d = data if isinstance(data, dict) else {}
    if "casualties" in d:
        dead = d["casualties"]
        return (f"{dead[0].get('ref')}: {dead[0].get('headline')}" + (f" (+{len(dead) - 1} more)" if len(dead) > 1 else "")
                if dead else "nothing died")
    if "proposals" in d:
        kinds = [str(p.get("fix_class") or next((a.get("kind") for a in p.get("actions") or []), "") or "fix").replace("_", " ")
                 for p in d["proposals"]]
        return (f"{len(kinds)} possible fix{'es' if len(kinds) > 1 else ''}: {', '.join(kinds[:4])}" if kinds
                else "no fix in the runbooks for this")
    if "findings" in d:
        found = d["findings"]
        return (str(found[0].get("title")) + (f" (+{len(found) - 1} more)" if len(found) > 1 else "") if found
                else "nothing wrong found")
    for key in ("sentence", "summary", "detail", "status"):
        if m := re.search(rf'"{key}":\s*"((?:[^"\\]|\\.)+)"', text):
            if key == "status":
                if m.group(1) == "blocked" and d.get("reason"):
                    return f"can't be tested: {d['reason']}"
                return {"awaiting_approval": "ready to test, once you approve it"}.get(m.group(1), m.group(1).replace("_", " "))
            return re.sub(r"\s+", " ", m.group(1).replace('\\"', '"').replace("\\n", " "))
    return "done"


LOGS = ("k8s_logs", "k8s_events", "promql_query")  # what the cluster wrote: never read as a tool's own answer


def problem_of(text: str, name: str = "") -> str | None:
    """The human part of a tool's error (None when the result is not an error)."""
    if text.lstrip().startswith("{"):
        if name in LOGS:
            return None
        said = _data(text)
        return str(said["error"]) if isinstance(said, dict) and said.get("error") else None
    if not text.startswith("ERROR:"):
        return None
    body = text[len("ERROR:"):].strip()
    for marker in (" This will keep failing", " Do not retry"):
        cut = body.find(marker)
        if cut != -1:
            body = body[:cut]
    return re.sub(r"\s+", " ", body).strip()


def make_console(**kw) -> Console:
    return SafeConsole(theme=THEME, highlight=False, **kw)


def summarize_result(name: str, text: str, width: int = 100) -> str:
    """One quiet line about what a tool returned, so the transcript shows evidence without a wall of text."""
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return "no output"
    if lines[0][0] in "{[" and (lines[0].strip() in ("{", "[") or _data(text) is not None) and name not in LOGS:
        try:
            said = clean(_in_words(name, text))
        except (AttributeError, TypeError, KeyError, IndexError):  # not the shape this tool usually answers in
            said = "done"
        return said if len(said) <= width else said[: width - 1] + "…"
    if lines[0] == "FINDINGS:":  # cluster reads lead with findings: show the first, count the rest
        found = [ln[2:] for ln in lines[1:] if ln.startswith("- ")]
        if found:
            more = f" (+{len(found) - 1} more findings)" if len(found) > 1 else ""
            return (found[0] if len(found[0]) <= width else found[0][: width - 1] + "…") + more
    first = re.sub(r"\s+", " ", lines[0]).strip()
    extra = f" (+{len(lines) - 1} more lines)" if len(lines) > 1 else ""
    if len(first) > width:
        first = first[: width - 1] + "…"
    return first + extra


def parse_description(description: str) -> tuple[str, list[tuple[str, str]]]:
    """Split the approval text (`headline` then `  label: value` lines) into a title and rows."""
    lines = description.strip().splitlines()
    if not lines:
        return "", []
    headline, rows, trailing = lines[0], [], []
    for ln in lines[1:]:
        m = re.match(r"^\s+([A-Za-z][A-Za-z ]{1,16}):\s+(.*)$", ln)
        if m:
            rows.append((m.group(1).strip(), m.group(2).strip()))
        elif ln.strip():
            trailing.append(ln.strip())
    if trailing:
        rows.append(("note", " ".join(trailing)))
    return headline, rows


class _Now:
    """Text made again each time it is drawn, so that a clock in it runs."""

    def __init__(self, text: Callable[[], Text]) -> None:
        self.text = text

    def __rich__(self) -> Text:
        return self.text()


class ChatUI:
    def __init__(self, console: Console, *, thread: str, handle: str, mode: str, model: str = "",
                 meter=None, checks=None) -> None:
        self.console, self.thread, self.handle, self.mode, self.model = console, thread, handle, mode, model
        self._status = None
        self.tool_count = 0
        self.meter = meter
        self.checks = list(checks or [])  # what this session is connected to (doctor.Check)
        self._turn_start = (0.0, 0)
        self.box = None  # the input line's suggestions (suggest.Box), told what the tools answered
        self._pending: dict[str, str] = {}  # call id -> its line, printed when the result arrives
        self._last_problem: str | None = None
        self._began: float | None = None  # when this answer started
        self._printing = threading.RLock()
        self._asking, self._held = False, []  # a question is open; what was printed meanwhile waits here
        self._changing = ""  # the approved change that is running now, if any
        self._live = False  # and whether it is in place already, and only watched
        self._canary_t0: float | None = None  # when its first step was told
        self._tested, self._race_at, self._race_rows = "", 0.0, []  # the submission being tested, and its picture
        self._writing = ""  # the answer so far, shown under the spinner until the whole message arrives
        self.asked, self._whole = "", ""  # what the person asked, and the last answer in full

    def turn_started(self) -> None:
        self._began, self._changing = time.monotonic(), ""
        self._pending.clear()
        self._last_problem = None
        self._writing = ""
        if self.meter is not None:
            self._turn_start = (self.meter.usd, self.meter.tokens)

    def turn_finished(self) -> None:
        """One quiet line: what this answer cost, and the session so far."""
        if self.meter is None or self.meter.tokens == self._turn_start[1]:
            return
        usd, toks = self.meter.usd - self._turn_start[0], self.meter.tokens - self._turn_start[1]
        this = self.meter.said(toks, usd)
        session = f"   session {self.meter.summary()}" if self.meter.calls and self._turn_start[1] else ""
        self.console.print(f"  [muted]↳ {this}{session}[/]")

    # ── framing ──────────────────────────────────────────────────────────

    def banner(self, opened_with_a_question: bool = False) -> None:
        from .llm import borrowed

        whose = borrowed(self.model) if self.model else ""
        if opened_with_a_question:  # it was just told what is connected and what is wrong
            self.console.print(Text.assemble(("  ◆ ", "accent"), (self.model or "default model", "bold"),
                                             ("  ·  reads freely, changes always ask  ·  /help", "muted")))
            if whose:
                self.console.print(f"    [muted]{whose}[/]")
            return
        title = Text.assemble(("sniffdog", "accent"), ("  know whether a fix worked", "muted"))
        meta = Text.assemble(
            (f"@{self.handle}", "bold"), (f" ({self.mode})", "muted"),
            ("  ·  ", "muted"), (self.model or "model: default", "muted"),
            ("  ·  ", "muted"), (f"session {self.thread}", "muted"))
        hint = Text.assemble(
            ("Ask about a symptom or paste an alert, for example: ", "muted"),
            "why is checkout restarting in shop?",
            ("\nNothing broken? Say ", "muted"), "let's practice", (" for a real incident to fix in its own namespace.",
                                                                  "muted"),
            ("\nRead-only investigation runs freely; changes always ask first.  /help for commands · ctrl-d exits",
             "muted"))
        connected = []
        if self.checks:
            from .doctor import checks_table

            connected = [Text(""), checks_table(self.checks)]
        body = [title, meta, *([Text(whose, style="muted")] if whose else []), *connected, Text(""), hint]
        self.console.print(Panel(Group(*body), border_style=ACCENT, padding=(0, 1)))

    def cluster_name(self) -> str:
        """The cluster this session talks to, for the line that is always on screen."""
        check = next((c for c in self.checks if c.name == "cluster"), None)
        if check is None:
            return ""
        return check.detail.split(" · ")[0] if check.ok else ("no cluster" if check.ok is False else "")

    def toolbar(self) -> str:
        cost = f" · {self.meter.summary()}" if self.meter is not None and self.meter.calls else ""
        where = f" · {self.cluster_name()}" if self.cluster_name() else ""
        return (f" sniffdog{where} · @{self.handle} ({self.mode}) · {self.tool_count} tool calls{cost} · "
                "/help  ctrl-d to exit ")

    def help(self) -> None:
        t = Table(box=None, show_header=False, pad_edge=False)
        for cmd, text in SLASH_COMMANDS.items():
            t.add_row(f"[accent]{escape(cmd)}[/]", text)
        self.console.print(t)

    # ── a turn in progress ───────────────────────────────────────────────

    def activity(self) -> str:
        """What the spinner says: the read in flight (and how many more), writing, or just thinking."""
        if self._changing:
            return "it is live; watching whether it holds" if self._live else DOING.get(self._changing, "working")
        if self._pending:
            first, *rest = self._pending.values()
            return first + (f" (+{len(rest)} more)" if rest else "")
        return "writing" if self._writing.strip() else "thinking"

    def preview(self, rows: int = 8) -> list[str]:
        """The last few lines of the answer being written, wrapped to the terminal."""
        import textwrap

        from . import answer

        width = max(20, self.console.width - 6)
        lines: list[str] = []
        for paragraph in answer.plain(clean(self._writing)).strip().splitlines():
            lines += textwrap.wrap(paragraph, width) or [""]
        return lines[-rows:]

    def _spinner_text(self) -> Text:
        clock = ""
        if self._began is not None and (gone := int(time.monotonic() - self._began)) >= 3:  # long enough to wonder
            clock = (f" {gone // 60}m {gone % 60:02d}s" if gone >= 60 else f" {gone}s") + " · ctrl-c stops"
        room = max(12, self.console.width - 4 - len(clock))  # one line: a spinner that wraps jumps about
        text = Text(clean(self.activity()).rstrip("…")[:room - 1] + "…" + clock, style="muted")
        for row in self._race():
            text.append("\n").append_text(row)
        for line in self.preview() if not self._pending and not self._changing else []:
            text.append("\n  " + line, style="not dim")
        return text

    def _race(self) -> list[Text]:
        """The running test as far as it is, read from its file at most once a second."""
        if self._changing != "test_change":
            return []
        from . import looks, race

        if time.monotonic() - self._race_at >= 1:
            self._race_at = time.monotonic()
            try:
                r = race.find(self._tested)
                self._race_rows = ([] if r is None else looks.race(r, self.console.width - 4) if r.get("points")
                                   else [Text(f"  {race.standing(r)}", style="muted")])
            except Exception:  # noqa: BLE001 - a picture of the test, never a reason to stop
                self._race_rows = []
        return self._race_rows

    def _relabel(self) -> None:
        if self._status is not None:
            self._status.update(_Now(self._spinner_text))

    def token(self, words: str) -> None:
        """A piece of the answer as the model writes it: shown live, replaced by the rendered message at the end."""
        self._writing += words
        self._relabel()

    @contextmanager
    def thinking(self, label: str = "thinking"):
        self._status = self.console.status(_Now(self._spinner_text), spinner="dots", spinner_style=ACCENT)
        self._status.start()
        try:
            with typing_ahead.unseen():
                yield self
        finally:
            self._status.stop()
            self._status = None

    def _quiet(self, fn: Callable[[], None]) -> None:
        """Print without fighting the spinner for the terminal line, and never over an open question."""
        with self._printing:  # a running test reports from its own thread
            if self._asking:
                self._held.append(fn)
                return
            if self._status is not None:
                self._status.stop()
            try:
                fn()
            finally:
                if self._status is not None:
                    self._status.start()

    def message(self, text: str) -> None:
        from rich.markdown import Markdown  # loaded with the first answer

        from . import answer, settings

        self._writing = ""  # the preview gives way to the finished, rendered message
        self._relabel()
        self._whole = answer.plain(text.strip())
        said, hidden = answer.short(self._whole, self.asked, self.console.width) if settings.on("short") else (self._whole, 0)

        def show():
            self.console.print()
            self.console.print(Markdown(said))
            if hidden:
                self.console.print(f"  [muted]… {hidden} more lines: /more[/]")
            self.console.print()

        self._quiet(show)

    def more(self) -> None:
        """The last answer, all of it."""
        from rich.markdown import Markdown

        self.console.print(Markdown(self._whole) if self._whole else "[muted]no answer yet[/]")

    def _call(self, name: str, line: str, went: bool | None = None) -> None:
        """A step, with how it went at its start (None: not known yet)."""
        style, mark = (("change", "▲") if name in CHANGES else
                       ("read", "›") if went is None else ("ok", "✓") if went else ("bad", "✗"))
        self.console.print(f"  [{style}]{mark}[/] {escape(line)}", no_wrap=True, overflow="ellipsis")

    def tool(self, name: str, args: dict, call_id: str | None = None) -> None:
        """A read is held until its result arrives, so each call is printed with what it found even when several
        run at once; a change, or anything long, is shown the moment it starts."""
        self.tool_count += 1
        line = call_line(name, args)
        if call_id is None or name in SHOWN_AT_ONCE:
            self._quiet(lambda: self._call(name, line))
            return
        self._pending[call_id] = line
        self._relabel()

    def result(self, name: str, text: str, call_id: str | None = None) -> None:
        text, remembered = feed.split(text)
        if self.box is not None:
            self.box.happened(name, text)
        line = self._pending.pop(call_id, None) if call_id is not None else None
        if name == self._changing:
            self._changing = ""
        if name in ("write_todos",):
            self._relabel()
            return

        def show():
            problem = problem_of(text, name)
            if line is not None:
                self._call(name, line, problem is None)
            cross = "" if line is not None else "[bad]✗[/] "  # its step was printed before it was known
            if problem is None:
                said = summarize_result(name, text, max(24, self.console.width - 26))  # room for "(+n more findings)"
                self.console.print(f"    [muted]└ {escape(said)}[/]", no_wrap=True, overflow="ellipsis")
            elif problem == self._last_problem:
                self.console.print(f"    [muted]└[/] {cross}[muted]same problem[/]")
            else:
                self._last_problem = problem
                self.console.print(f"    [muted]└[/] {cross}{escape(problem)}")
            for note in remembered:  # what memory put beside it: the person sees what the model was reminded of
                self.console.print(f"    [accent]↺[/] [muted]remembered:[/] {escape(clean(note))}", no_wrap=True,
                                   overflow="ellipsis")

        self._quiet(show)
        self._relabel()

    def canary_event(self, event: dict) -> None:
        """One line per canary phase as it happens (called from the harness thread while the turn waits)."""
        kind = event.get("type", "")
        self._live = kind == "watching" or self._live and kind not in ("rollback", "verdict")
        if kind not in _PHASES:
            return
        now = time.monotonic()
        if self._canary_t0 is None or not self._changing and now - self._canary_last > 600:  # one that was approved says itself when it begins
            self._canary_t0 = now
        self._canary_last = now
        label, style = _PHASES[kind]
        content = str(event.get("content", ""))
        if kind == "canary_verdict" and content.lower().startswith(("refuted", "harm")):
            style = "bad"
        if kind == "rollback" and (event.get("metadata") or {}).get("ok") is False:
            label, style = "not undone", "bad"
        mark = "✗" if style == "bad" else "✓"
        self._quiet(lambda: self.console.print(
            f"    [{style}]{mark}[/] [muted]{now - self._canary_t0:4.0f}s[/]  [{style}]{escape(label)}[/]"
            f"  [muted]{escape(content[:100])}[/]"))

    # ── approvals ────────────────────────────────────────────────────────

    def approval_card(self, req: dict) -> Panel:
        headline, rows = parse_description(clean(req.get("description") or req["name"]))
        now, where = req.get("now") or {}, ""  # what each setting has now, read for this question (agent.values_now)
        if req.get("cluster"):
            rows.insert(0, ("cluster", clean(req["cluster"])))
        table = Table(box=None, show_header=False, pad_edge=False, expand=True)
        table.add_column(style="muted", no_wrap=True, width=12)
        table.add_column(overflow="fold")
        note = ""
        for label, value in rows:
            if label == "note":
                note = value
                continue
            where = value if label == "where" else where
            name, _, new = value.partition(": ")
            if label == "change" and (old := now.get((where, name))) is not None:
                table.add_row(label, Text.assemble((f"- {name}: {old}", RED), "\n", (f"+ {name}: {new}", GREEN)))
            else:
                table.add_row(label, Text(value, style="bad" if label == "aborts if" and value != "none" else ""))
        parts = [Text(headline, style="bold")] + ([Text(""), table] if table.row_count else [])
        if note:
            parts += [Text(""), Text(note, style="muted")]
        return Panel(Group(*parts), title=f"[bold {AMBER}]▲ approval needed[/]", title_align="left", border_style=AMBER,
                     box=ROUNDED, padding=(1, 2), width=min(self.console.width, WIDE))

    async def approve(self, req: dict, ask: Callable[[str], "object"], code: str = "") -> dict:
        """`ask(prompt)` returns the typed answer (an awaitable): y / n / a reason to reject. ``code``: what to type
        for yes where keys typed too early can't be told apart (Git Bash)."""
        def show():
            self.console.print()
            self.console.print(self.approval_card(req))
            for row in keys(self.console, (code or "y", "yes, go ahead"), ("n", "no")):
                self.console.print(row)
            self.console.print("  [muted]or type why not, and it looks for another way[/]")
        with self._printing:  # from here on nothing else is drawn until there is an answer
            self._asking = True
            if self._status is not None:
                self._status.stop()
        try:
            show()
            typing_ahead.forget()
            answer = said = (await ask("approve? › ")).strip()
            if plain_yes(answer):
                answer = "y"
            elif sounds_like_yes(answer):  # neither a yes to act on nor a no to record: ask
                self.console.print("  [muted]Is that a yes to exactly the change above?[/]")
                typing_ahead.forget()
                answer = (await ask("y or n › ")).strip()
                answer = answer if answer.lower() not in ("", "n", "no") else said
            if code and answer.lower() in ("y", "yes"):
                answer = (await ask(f"type {code} to approve › ")).strip()
                answer = "" if answer.lower() in ("y", "yes") else answer
        except (KeyboardInterrupt, EOFError):  # nothing is approved by leaving, and nothing is declined by it either
            answer = None
        finally:
            with self._printing:
                self._asking = False
                held, self._held = self._held, []
                for fn in held:
                    fn()
        if answer is None:
            from .lessons import LEFT_OPEN

            self.console.print("  [muted]■ nothing was started. Ask for it again whenever you like.[/]\n")
            if self._status is not None:
                self._status.start()
            return {"type": "reject", "message": LEFT_OPEN}
        if answer.lower() in ((code,) if code else ("y", "yes")):
            self.console.print(f"  [ok]✓ approved[/]: {STARTED.get(req['name'], 'starting')}\n")
            self._changing, self._race_at, self._live, self._canary_t0 = req["name"], 0.0, False, None
            self._tested = str((req.get("args") or {}).get("submission_id") or "")
            self._relabel()
            if self._status is not None:
                self._status.start()
            return {"type": "approve"}
        reason = answer if answer.lower() not in ("", "n", "no") else "not approved"
        self.console.print(f"  [bad]✗ rejected[/]: {escape(reason)}\n")
        if self._status is not None:
            self._status.start()
        return {"type": "reject", "message": reason}

    def verdict(self, backend) -> None:
        """How the test that was approved last ended."""
        try:
            self.console.print(verdict_card(backend.referee_view(self._tested)))
        except Exception:  # noqa: BLE001 - not one of the referee's, or already gone: the tracker has it
            self.console.print("  [ok]✓[/] the test is over: [accent]sniffdog fixes[/] shows how it went")

    def interrupted(self) -> None:
        self.console.print("  [muted]■ stopped. Ask something else, or go on from here.[/]")
        if self._changing:  # it was approved and has started: stopping the answer doesn't undo that
            self.console.print("  [change]▲[/] The change you approved goes on by itself: /fixes shows how it went.")

    def switched(self, from_spec: str, to_spec: str, reason: str) -> None:
        """The provider failed over: say so once, and name the model now answering."""
        self.model = to_spec
        self._quiet(lambda: self.console.print(
            f"  [change]⚠[/] [muted]{escape(from_spec)} is unavailable ({escape(reason)}); "
            f"continuing on[/] [bold]{escape(to_spec)}[/]"))


# ── the canary, live ─────────────────────────────────────────────────────────

# harness event type -> (label, style of the mark)
_PHASES = {
    "verification": ("checked", "muted"),
    "dry_run": ("dry-run accepted", "muted"),
    "approved": ("approved", "ok"),
    "canary_started": ("canary arms created", "ok"),
    "canary_ready": ("arms serving traffic", "ok"),
    "part_started": ("some of its pods first", "ok"),
    "part_held": ("stays on them for now", "ok"),
    "pod_replaced": ("freed a stuck pod", "change"),
    "settling": ("a pod is too young", "muted"),
    "silent": ("no readings", "change"),
    "heard_again": ("readings are back", "ok"),
    "canary_verdict": ("judged", "ok"),
    "promote": ("promoted to the workload", "ok"),
    "apply": ("applied", "ok"),
    "watching": ("live", "ok"),
    "canary_cleanup": ("clean-up", "muted"),
    "rollback": ("rolled back", "change"),
    "held": ("held", "change"),
    "verdict": ("verdict", "ok"),
}

_WAITING = {
    None: "starting",
    "approved": "creating canary arms",
    "canary_started": "waiting for both arms to serve traffic",
    "canary_ready": "judging treatment against control (sequential test)",
    "part_started": "waiting for them to be ready, one after the other",
    "settling": "waiting until it has run for a minute",
    "silent": "waiting for readings",
    "heard_again": "judging treatment against control (sequential test)",
    "canary_verdict": "applying the verified change",
    "promote": "verifying the live workload",
    "apply": "verifying the live workload",
    "watching": "watching whether it holds",
}


class CanaryView:
    """A timeline that fills in as the harness reports progress; a spinner row shows what it is waiting on."""

    def __init__(self, console: Console, title: str = "") -> None:
        self.console, self.title = console, title
        self.rows: list[tuple[float, str, str, str]] = []  # (seconds, label, detail, style)
        self.last: str | None = None
        self.t0 = 0.0
        self.finished = False
        self._live = None

    def feed(self, event: dict) -> None:
        kind = event.get("type", "")
        if kind not in _PHASES:
            return
        label, style = _PHASES[kind]
        content = str(event.get("content", ""))
        if kind == "canary_verdict" and content.lower().startswith(("refuted", "harm")):
            style = "bad"
        if kind == "rollback" and (event.get("metadata") or {}).get("ok") is False:
            label, style = "not undone", "bad"
        self.rows.append((time.monotonic() - self.t0, label, content[:140], style))
        self.last = kind
        if self._live is not None:
            self._live.update(self)

    def __rich__(self):
        t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 1))
        t.add_column(width=2)
        t.add_column(style="muted", width=6, justify="right")
        t.add_column(no_wrap=True)
        t.add_column(style="muted", overflow="ellipsis", no_wrap=True)
        for secs, label, detail, style in self.rows:
            t.add_row(Text("✓" if style != "bad" else "✗", style=style), f"{secs:4.0f}s", Text(label, style=style),
                      detail)
        if not self.finished:
            from rich.spinner import Spinner

            t.add_row(Spinner("dots", style=ACCENT), "", Text(_WAITING.get(self.last, "working"), style="muted"), "")
        return Panel(t, title=f"[accent]canary[/] {escape(self.title)}", title_align="left", border_style=ACCENT,
                     padding=(0, 1))

    @contextmanager
    def live(self):
        from rich.live import Live

        self.t0 = time.monotonic()
        with Live(self, console=self.console, refresh_per_second=8, transient=False) as live:
            self._live = live
            try:
                yield self
            finally:
                self.finished = True
                live.update(self)
                self._live = None
        self.console.print()  # a gap before whatever prints next


# A yes and nothing else. "Yes, test it" is no yes to shipping, and "yes, but …" is no yes at all: those are asked again.
_YES = re.compile(r"y|yes(?: (?:please|go ahead|do it|ship it|do that|go for it))*")
_YES_LIKE = re.compile(r"(?:y|yes|yep|yeah|yup|sure|ok|okay|approved?|ship it|go ahead|do it|go for it|lgtm)\b.*", re.S)


def _bare(answer: str) -> str:
    return " ".join(re.sub(r"[,.!]", " ", answer.lower()).split())


def plain_yes(answer: str) -> bool:
    return bool(_YES.fullmatch(_bare(answer)))


def sounds_like_yes(answer: str) -> bool:
    return bool(_YES_LIKE.fullmatch(_bare(answer)))


def proof_bar(lower: float, upper: float, effect: float, *, span: float = 1.0, width: int = 41) -> Text:
    """The causal 95% confidence sequence on a -span..+span axis. The filled run is the interval, the dot is the
    estimate, and the bar marks zero: an interval entirely right of zero is a proven benefit, one that straddles
    zero is not proven yet."""
    def pos(x: float) -> int:
        return max(0, min(width - 1, round((x + span) / (2 * span) * (width - 1))))

    lo, hi, zero, dot = pos(lower), pos(upper), pos(0.0), pos(effect)
    text = Text()
    for i in range(width):
        if i == dot:
            ch, style = "●", "bold"
        elif lo <= i <= hi:
            ch = "█"
            style = ACCENT if lower > 0 else ("red" if upper < 0 else "yellow")
        elif i == zero:
            ch, style = "│", "muted"
        else:
            ch, style = "─", "muted"
        text.append(ch, style=style)
    return text


def outcome_card(console: Console, contract_id: str, result: dict, status_markup: str) -> None:
    """The last thing a review prints: what happened and why, in a box."""
    outcome = str(result.get("outcome") or result.get("status") or "?")
    colour = ACCENT if outcome == "confirmed" else ("red" if outcome in ("refuted", "aborted", "failed",
                                                                          "rolled_back") else "yellow")
    body = [Text.from_markup(f"{status_markup}  [muted]evidence:[/] {escape(str(result.get('evidence') or '-'))}")]
    if result.get("detail"):
        body += [Text(""), Text(str(result["detail"]))]
    if result.get("resolved_detail"):  # apart from the outcome: is the original trouble gone?
        said = {True: "yes", False: "no"}.get(result.get("resolved"), "not shown")
        body += [Text(""), Text(f"resolved: {said}. {result['resolved_detail']}")]
    console.print(Panel(Group(*body), title=f"[bold]{escape(contract_id)}[/]", title_align="left",
                        border_style=colour, padding=(0, 2)))


# ── the referee: a verdict reads as one card that leads with the answer ──────────────

_WORD_STYLE = {"proven": "ok", "weak proof": "change", "resolved": "ok", "improved": "ok", "not improved": "change", "applying": "accent",
               "not proven": "change", "not undone": "bad", "made things worse": "bad", "couldn't tell": "change",
               "blocked": "change", "rejected": "muted", "waiting for approval": "accent", "testing": "accent"}


def _moved(effect_pct: float, direction: str | None) -> str:
    """The effect in the words of the claim: a fix that should lower memory and did reads "67.5% lower"."""
    if direction not in ("down", "up"):
        return f"{effect_pct:+g}%"
    better = "lower" if direction == "down" else "higher"
    worse = "higher" if direction == "down" else "lower"
    return f"{abs(effect_pct):g}% {better if effect_pct >= 0 else worse}"


def _band(ci: list[float], direction: str | None) -> str:
    """The interval in the same words: "50.2% to 60.5%", and "9.3% higher to 4.1% lower" where it reaches to both sides."""
    low, high = ci
    if direction not in ("down", "up") or low >= 0:
        return f"{low:g}% to {high:g}%"
    return f"{-high:g}% to {-low:g}%" if high <= 0 else f"{_moved(low, direction)} to {_moved(high, direction)}"


def verdict_card(view: dict) -> Panel:
    sid, words = view.get("submission_id", ""), view.get("words", "")
    style = _WORD_STYLE.get(words, "")
    rows = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
    rows.add_column(style="muted", no_wrap=True)
    rows.add_column(overflow="fold")
    who = str(view.get("agent", "")).removeprefix("agent:")
    rows.add_row("proposed by", escape("Sniffdog" if who == "sniffdog" else who))
    part = view.get("part")  # tested on some of the workload's own pods
    if view.get("metric"):
        pods = view.get("pods") or [1, 1]
        how = "" if view.get("evidence") != "causal" else "against an unchanged copy" if max(pods) == 1 else \
            f"{pods[0]} changed {'copy' if pods[0] == 1 else 'copies'}, {pods[1]} unchanged"
        if part:
            how = f"{part['size']} changed pod{'' if part['size'] == 1 else 's'}, {part['beside']} restarted as before"
        named = (f", from {view['read_from']}" if view.get("read_from") else "") + (f", in {view['metrics_at']}" if view.get("metrics_at") else "")
        rows.add_row("measured", escape(view["metric"].replace("_", " ") + named) + (f"  [muted]{how}[/]" if how else ""))
    ci = view.get("ci_pct")
    if ci and view.get("effect_pct") is not None:
        span = max(1.0, max(abs(ci[0]), abs(ci[1])) / 100 * 1.2)
        rows.add_row("effect", Text.assemble(proof_bar(ci[0] / 100, ci[1] / 100, view["effect_pct"] / 100, span=span),
                                             f"  {_moved(view['effect_pct'], view.get('direction'))}",
                                             (f"  (95% interval {_band(ci, view.get('direction'))})", "muted")))
    guards = view.get("guardrails") or {}
    if guards.get("checked") or guards.get("unchecked"):
        g = ", ".join(m.replace("_", " ") for m in guards.get("checked") or []) or "none"
        missing = [m.replace("_", " ") for m in guards.get("unchecked") or []]
        rows.add_row("also watched", escape(g) + (f"  [muted](no data here for {escape(', '.join(missing))})[/]"
                                                  if missing else ""))
    promotion = view.get("promotion")
    put_back = view.get("put_back")
    held = part and part.get("state") == "held" and not promotion
    rows.add_row(f"your {view.get('noun') or 'deployment'}", "changed for the test, then put back" if put_back else
                 f"[change]{part['size']} of {part['of']} pods have the change[/]" if held else
                 "[change]changed[/]" if view.get("production_touched") else "not changed")
    if promotion and promotion != "applied_as_test":
        rows.add_row("promotion", escape(promotion.replace("_", " ")))
    if view.get("since_shipped"):
        rows.add_row("since it shipped", escape(view["since_shipped"]))
    if words == "waiting for approval":
        how = (f"changes {part['size']} of its {part['of']} pods; undone if it does not help" if part else
               f"changes the {view.get('noun') or 'deployment'} itself; undone if it does not help" if view.get("on_copy") is False
               else "tests it on a copy")
        rows.add_row("approve", f"[accent]sniffdog referee approve {escape(sid)}[/]  [muted]{how}[/]")
        rows.add_row("reject", f"[accent]sniffdog referee reject {escape(sid)} --reason \"...\"[/]")
    elif again := view.get("again"):
        rows.add_row("test it again", f"[accent]{escape(again['command'])}[/]")
    elif (words in ("proven", "weak proof") or part and words == "improved") and not view.get("promotion"):
        rest = part["of"] - part["size"] if held else 0
        ships, declines = (f"ships it to the other {rest if rest > 1 else 'one'}", "puts it back") if held else ("ships it", "")
        rows.add_row("promote", f"[accent]sniffdog referee promote {escape(sid)}[/]  [muted]{ships}[/]")
        rows.add_row("decline", f"[accent]sniffdog referee reject {escape(sid)} --reason \"...\"[/]"
                     + (f"  [muted]{declines}[/]" if declines else ""))
    body = Group(Text(view.get("sentence", ""), style=f"bold {style}".strip()), Text(""), rows)
    return Panel(body, title=f"[accent]verdict[/] {escape(sid)}", title_align="left", border_style=style or ACCENT,
                 padding=(1, 2))


def scorecard_table(cards: dict) -> Table:
    t = Table(box=None, show_header=True, header_style="muted", pad_edge=False, padding=(0, 1))
    t.add_column("agent", no_wrap=True, min_width=10)
    for col in ("proven", "not proven", "worse", "unclear", "blocked", "score", "effect"):
        t.add_column(col, justify="right", no_wrap=True)
    for agent, c in sorted(cards.items(), key=lambda kv: -kv[1].get("wilson_lower_bound", 0)):
        eff = c.get("median_effect_pct")
        t.add_row(escape(agent), f"[ok]{c['proven']}[/]", str(c["not_proven"]),
                  f"[bad]{c['made_worse']}[/]" if c["made_worse"] else "0", str(c["couldnt_tell"]), str(c["blocked"]),
                  f"{c['wilson_lower_bound']:.2f}" if c["trials"] else "-", f"{eff:+g}%" if eff is not None else "-")
    return t
