"""`sniffdog brief --live`: stays open, for days if need be, and writes down every death as it happens.

At a terminal it is one line per death and a calm status line. As a service, or into a file, it says when it began, each death, and
when it could not see the cluster and when it could again, each with its time. The channel, when Slack is connected, hears the same.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import sys
import threading
import time
from pathlib import Path
from xml.sax.saxutils import escape as xml

import typer
from rich.markup import escape

from . import blackbox as B
from . import kit

EVERY = 0.5  # seconds between two looks at what the watches brought
ASLEEP = 45.0  # a pause between two looks that nothing here takes: the computer slept
NOW = time.time


def _console():
    from .brief_cli import _console as console

    return console()


def record(clients: kit.Kube, namespaces: list[str] | None, system: bool, *, with_logs: bool = False, known: list[str] | None = None) -> None:
    """Stay open and record each death as it happens. Ctrl-C, a stopped service and a closed terminal all end it cleanly.
    ``namespaces``: None for all, those made later as well; ``known``: the ones there are now."""
    from backend.harness import kube

    from . import slack, slack_post
    from .brief_cli import CLIENTS, _since_words

    console, here = _console(), bool(sys.stdout.isatty())
    try:
        store = B.Store()
    except Exception as exc:  # noqa: BLE001 - no room, no rights: say it instead of a stack of code
        kit.say_error(f"The record of deaths can't be opened ({escape(str(exc))}): {escape(str(B.db_path()))}")
    mark, name = kube.cluster_mark(), kube.cluster_label()
    scope = B.scope_words(namespaces if namespaces and len(namespaces) <= 4 else None, system)
    started = NOW()

    def line(text: str, at: float | None = None) -> None:
        clock = kit.clock(at or NOW()) if here else time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at or NOW()))
        console.print(f"    [muted]{clock}[/] {text}", soft_wrap=not here)

    def on_death(d: dict) -> None:
        kept = len(d.get("logs") or [])
        exit_code = f" (exit {d['exit_code']})" if d.get("exit_code") not in (None, 0) else ""
        more = f"  [muted](and {d['missed']} before it that nobody saw)[/]" if d.get("missed") else ""
        line(f"[bad]●[/] [bold]{escape(d['namespace'])}/{escape(d.get('workload') or d['pod'])}[/]  "
             f"{escape(str(d.get('reason') or 'died'))}{escape(exit_code)}  "
             f"[muted]{f'{kept} log lines kept' if kept else 'no logs were left to keep'}[/]{more}", d.get("finished"))
        if courier is not None:
            courier.died(d)

    def on_gap(since: float, until: float, why: str, deaths: int) -> None:
        read = f"{deaths} {'death was' if deaths == 1 else 'deaths were'} read from the cluster afterwards" if deaths else \
            "the cluster remembers no death from it"
        if not why:
            if deaths:
                line(f"[accent]●[/] since it last ran ({_when(since)}): {read}")
            return
        line(f"[change]▲[/] not watched from {_when(since)} to {_when(until)} ({escape(why)}): {read}")
        if courier is not None:
            courier.back(since, until, deaths, why)

    def note(said: str) -> None:
        line(f"[muted]slack:[/] {escape(said)[:300]}")

    def fresh() -> kit.Kube:
        kit.forget()  # for the buttons too: they work with the same clients
        return CLIENTS()

    rec = B.Recorder(clients.core, clients.apps, store, namespaces, on_death=on_death, on_gap=on_gap, fresh=fresh, cluster=mark, known=known)
    rec.include_system = system
    courier = listener = None
    if slack.configured():
        courier = slack_post.Courier(name, mark, with_logs=with_logs, on_note=note)
        listener = slack.Listener(on_note=note)
    console.print(f"  [accent]●[/] live: recording each death in {escape(scope)} as it happens  [muted]Ctrl-C stops · to keep it running "
                  "without a terminal: sniffdog brief --live --schedule login[/]")
    if _already_there(store, mark, scope):
        line("[muted]another window records this too: both show each death, and it is kept once[/]")
    try:
        rec.write(store.prune)
        rec.write(lambda: store.set_meta("started", store.meta("started") or started))
        rec.write(lambda: store.set_meta("pid", os.getpid()))
        rec.start()
        if courier is not None:
            courier.start()
        if listener is not None and not listener.start():
            line("[muted]slack: buttons need the app-level token: sniffdog setup --slack[/]")
        with _ends_cleanly(), console.status("", spinner="dots") as status:
            _watch(rec, store, scope, started, line, status, _since_words)
    except KeyboardInterrupt:
        pass
    finally:
        rec.close()
        rec.beat(scope)
        rec.write(lambda: store.set_meta("pid", 0))
        if listener is not None:
            listener.stop()
        if courier is not None:
            courier.stop()
        if rec.unsaved:
            console.print(f"  [bad]✗[/] {len(rec.unsaved)} deaths could not be written: {escape(rec.full)}")
        done = f"stopped after {_since_words(NOW() - started)}: {rec.captured} {'death' if rec.captured == 1 else 'deaths'} recorded"
        console.print(f"  {done}; the next brief reads them.") if here else line(done)
        from . import telemetry

        telemetry.event("blackbox", hours=round((NOW() - started) / 3600, 2), captured=rec.captured)


def _watch(rec: "B.Recorder", store: "B.Store", scope: str, started: float, line, status, words) -> None:
    next_prune, next_beat, seen, was, full = NOW() + 3600, 0.0, NOW(), "", ""
    while True:
        rec.pump(EVERY)
        now = NOW()
        if now - seen > ASLEEP:
            rec.slept_at = now
        seen = now
        if now >= next_beat or next_beat - now > 60:  # (the clock may be set back)
            rec.beat(scope)
            next_beat = now + 30
        if now >= next_prune:
            rec.write(store.prune)
            next_prune = now + 3600
        while rec.notes:
            line(f"[change]▲[/] {escape(rec.notes.pop(0))}")
        problem = rec.problem
        if problem and not was and now - (rec.blind_since or now) > 15:
            line(f"[change]▲[/] can't see the cluster: {escape(problem)} [muted]Trying again.[/]")
            was = problem
        elif was and not problem:
            line("[accent]●[/] sees the cluster again")
            was = ""
        if rec.full != full:
            line(f"[bad]✗[/] {escape(rec.full)}: deaths are kept in memory until there is room again" if rec.full else
                 "[accent]●[/] writes to the record again")
            full = rec.full
        status.update(f"[muted]watching for {words(now - started)} · {rec.captured} {'death' if rec.captured == 1 else 'deaths'} recorded[/]"
                      + (f"  [bad]can't see the cluster: {escape(problem[:100])}[/]" if problem else ""))


def _when(at: float) -> str:
    today = time.localtime(at)[:3] == time.localtime()[:3]
    return time.strftime("%H:%M" if today else "%a %H:%M", time.localtime(at))


def _already_there(store: "B.Store", mark: str, scope: str) -> bool:
    row = store.con.execute("SELECT 1 FROM watched WHERE cluster=? AND scope=? AND until > ? LIMIT 1", [mark, scope, NOW() - 40]).fetchone()
    return bool(row) and bool(store.meta("pid"))


class _ends_cleanly:
    """A stopped service (SIGTERM) and a closed terminal (SIGHUP) end it as Ctrl-C does: what is under way is written down first."""

    def __enter__(self) -> None:
        def stop(*_) -> None:
            raise KeyboardInterrupt

        self.before = {}
        if threading.current_thread() is threading.main_thread():
            for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
                if (sig := getattr(signal, name, None)) is not None:
                    self.before[sig] = signal.signal(sig, stop)

    def __exit__(self, *_) -> None:
        for sig, old in self.before.items():
            signal.signal(sig, old)


# ── without a terminal ───────────────────────────────────────────────────────

def service_lines(args: list[str], platform: str | None = None) -> tuple[str, list[str]]:
    """How `brief --live` runs from every login on, on this system: (where it goes, what to paste). Nothing is installed. A service
    does not start from the person's shell, so the way to their programs (a cloud's login helper) and their kubeconfig go with it."""
    from .brief_cli import _sh

    platform = platform or sys.platform
    exe, path = shutil.which("sniffdog") or "sniffdog", os.getenv("PATH", "")
    kubeconfig = os.getenv("KUBECONFIG") or str(Path.home() / ".kube" / "config")
    words, log = [exe, "brief", "--live", *args], Path.home() / ".sniffdog" / "live.log"
    if platform == "win32":
        def ps(w: str) -> str:
            return "'" + w.replace("'", "''") + "'"

        where = f"$env:KUBECONFIG={ps(kubeconfig)}; " if os.getenv("KUBECONFIG") else ""  # set in this window only, as far as anyone knows
        run = f"$env:PYTHONUTF8=1; {where}& {ps(exe)} {' '.join(ps(w) if ' ' in w else w for w in words[1:])} *>> {ps(str(log))}"
        # a task made by schtasks ends after three days, and when a laptop is unplugged
        return "PowerShell", [f"$run = New-ScheduledTaskAction -Execute powershell.exe -Argument {ps(f'-NoProfile -WindowStyle Hidden -Command {chr(34)}{run}{chr(34)}')}",
                              "$how = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                              "-RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)",
                              "$when = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME",
                              "Register-ScheduledTask 'Sniffdog live' -Action $run -Settings $how -Trigger $when -Force",
                              "Start-ScheduledTask 'Sniffdog live'"]
    if platform == "darwin":
        items = "".join(f"    <string>{xml(w)}</string>\n" for w in words)
        plist = Path.home() / "Library" / "LaunchAgents" / "dev.sniffdog.live.plist"
        body = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>\n  <key>Label</key><string>dev.sniffdog.live</string>\n'
                f"  <key>ProgramArguments</key><array>\n{items}  </array>\n  <key>EnvironmentVariables</key><dict>\n    <key>PATH</key><string>{xml(path)}"
                f"</string>\n    <key>KUBECONFIG</key><string>{xml(kubeconfig)}</string>\n  </dict>\n  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key>"
                f"<true/>\n  <key>StandardOutPath</key><string>{xml(str(log))}</string>\n  <key>StandardErrorPath</key><string>{xml(str(log))}</string>\n"
                "</dict></plist>")
        return "a terminal", [f"cat > {_sh(str(plist))} <<'EOF'", *body.split("\n"), "EOF",
                              f"launchctl bootstrap gui/$(id -u) {_sh(str(plist))}"]
    unit = Path.home() / ".config" / "systemd" / "user" / "sniffdog-live.service"

    def quoted(w: str) -> str:  # systemd's own rules: % starts a specifier, $ a variable
        w = w.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        return f'"{w}"' if re.search(r"[\s\"']", w) else w

    def setting(name: str, value: str) -> str:
        return 'Environment="' + f"{name}={value}".replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    return "a terminal", [f"mkdir -p {_sh(str(unit.parent))} && cat > {_sh(str(unit))} <<'EOF'", "[Unit]",
                          "Description=Sniffdog: record every death in the cluster", "", "[Service]", f"ExecStart={' '.join(map(quoted, words))}",
                          setting("PATH", path), setting("KUBECONFIG", kubeconfig), "Restart=on-failure", "RestartSec=30", "", "[Install]",
                          "WantedBy=default.target", "EOF", "systemctl --user daemon-reload && systemctl --user enable --now sniffdog-live",
                          "loginctl enable-linger  # it goes on when you log out"]


def show_service(args: list[str]) -> None:
    console = _console()
    where, lines = service_lines(args)
    console.print(f"Paste this into {where} to keep `sniffdog brief --live` running from every login on:\n")
    for text in lines:
        console.print(escape(text), soft_wrap=True, highlight=False)  # as it is: a here-document ends only where EOF begins a line
    end = {"win32": "Unregister-ScheduledTask 'Sniffdog live'", "darwin": "launchctl bootout gui/$(id -u)/dev.sniffdog.live"}.get(
        sys.platform, "systemctl --user disable --now sniffdog-live")
    log = "journalctl --user -u sniffdog-live" if sys.platform.startswith("linux") else str(Path.home() / ".sniffdog" / "live.log")
    refused = " If Windows answers \"Access is denied\", paste it into a PowerShell that runs as administrator." if sys.platform == "win32" else ""
    console.print(f"\n[muted]What it says: {escape(log)}. To end it: {escape(end)}.{refused}\nIt needs a login to the cluster that works without "
                  "you, and the Slack tokens where this account finds them: the keychain, or SNIFFDOG_SLACK_BOT_TOKEN and "
                  "SNIFFDOG_SLACK_APP_TOKEN.[/]", soft_wrap=True)
    raise typer.Exit(0)
