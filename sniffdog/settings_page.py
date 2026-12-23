"""The Settings page: the list on the left, what the chosen one does on the right. Enter, space or a click switches it."""

from __future__ import annotations

from rich.markup import escape
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Footer, Static

from . import settings


class Settings(Horizontal):
    BINDINGS = [Binding("space", "switch", "switch")]
    DEFAULT_CSS = """
    Settings { height: 1fr; padding: 0 1; margin-top: 1; }
    Settings DataTable { width: 4fr; height: 1fr; }
    Settings VerticalScroll { width: 3fr; height: 1fr; padding: 1 2; border: round #1e293b; }
    """

    def compose(self) -> ComposeResult:
        table = DataTable(id="settings-table", cursor_type="row", zebra_stripes=True, cursor_foreground_priority="renderable")
        table.add_column("now", key="now", width=8)  # first: what a narrow window cuts off is the rest
        table.add_column("setting", key="name")
        table.add_column("", key="group")
        yield table
        with VerticalScroll(classes="detail"):
            yield Static("", id="settings-detail")

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.border_title = "settings"
        for s in settings.ALL:
            table.add_row(self._now(s), s.name, Text(s.group.lower(), style="#64748b"), key=s.key)
        self._explain()

    @staticmethod
    def _now(s: settings.Setting) -> Text:
        now = settings.value(s.key)
        if len(s.choices) > 2:
            return Text(now, style="bold #7dd3fc")
        return Text("● on", style="bold #34d399") if now == "on" else Text("○ off", style="#94a3b8")

    def _chosen(self) -> settings.Setting:
        return settings.ALL[max(0, self.query_one(DataTable).cursor_row)]

    def _explain(self, problem: str = "") -> None:
        s, held = self._chosen(), settings.locked(self._chosen().key)
        lines = [f"[bold]{escape(s.name)}[/]", ""]
        if len(s.choices) > 2:
            lines += [escape(s.yes), "", "[#94a3b8]choices: " + ", ".join(s.choices) + "[/]"]
        else:
            lines += [f"[#34d399]on[/]   {escape(s.yes)}", "", f"[#94a3b8]off[/]  {escape(s.no)}"]
        if held:
            lines += ["", f"[#fbbf24]Decided by the variable {held}. Unset it to choose here.[/]"]
        elif problem:
            lines += ["", f"[#f87171]{escape(problem)}[/]"]
        lines += ["", "[#64748b]enter switches it · used at once, kept on this machine", settings.NOT_HERE + "[/]"]
        self.query_one("#settings-detail", Static).update(Text.from_markup("\n".join(lines)))

    @on(DataTable.RowHighlighted)
    def moved(self, event: DataTable.RowHighlighted) -> None:
        event.stop()
        self._explain()

    @on(DataTable.RowSelected)
    def selected(self, event: DataTable.RowSelected) -> None:
        event.stop()
        self.action_switch()

    def action_switch(self) -> None:
        s, problem = self._chosen(), ""
        try:
            settings.switch(s.key)
        except (ValueError, OSError) as exc:
            problem = str(exc)
        self.query_one(DataTable).update_cell(s.key, "now", self._now(s))
        self._explain(problem)


class SettingsApp(App[None]):
    """The page on its own: `sniffdog settings`, and `/settings` in the chat."""

    BINDINGS = [Binding("escape", "quit", "back"), Binding("q", "quit", "back", show=False)]

    @property
    def CSS(self) -> str:  # the home screen's looks
        from .tui import Home

        return Home.CSS

    def compose(self) -> ComposeResult:
        yield Settings()
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).focus()
