"""`sniffdog try -- <command>`: any change to a Deployment gets an undo timer.

    sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40

runs the command, finds what it changed, arms an undo in the cluster and has it show there that it works (then it fires
even if this terminal closes), and watches the rollout and the metrics. `k` keeps the change, `u` undoes it now, `+` gives
five more minutes. A change that crash-loops, gets OOMKilled or clearly hurts errors or latency is undone at once, with the
reason.

What is said here is looked at first: "armed in the cluster" once the undo has run there as a dry run, "kept" once its timer
is gone, "nothing changed" when kubectl said so beforehand or nothing did.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Iterator, Optional

import typer
from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from backend.harness import reach as R
from backend.harness import undo as U
from backend.harness import volumes

from . import kit, suggest

NOW: Callable[[], float] = time.time
SLEEP: Callable[[float], None] = time.sleep
POLL_SECONDS = 5.0
# record["cluster_timer"]["state"], beside U.CHECKING, U.PROVEN and U.UNPROVEN
ARMING = "arming"
OFF = "off"  # somebody kept the change, and this account may only switch the timer off, not delete it
NONE = "none"


def clients_for(context: Optional[str] = None) -> U.Clients:
    """The undo timer's clients, from the one shared cluster connection."""
    k = kit.kube(context)

    def version() -> str:
        from backend.harness import kube as kb

        try:
            return str(kb.get_json(k.api, "/version").get("gitVersion") or "")
        except Exception:  # noqa: BLE001
            return ""

    return U.Clients(apps=k.apps, core=k.core, batch=k.batch, rbac=k.rbac, version=version, context=k.context,
                     api=k.api)


CLIENTS: Callable[[Optional[str]], U.Clients] = clients_for  # tests replace it


def _console():
    return kit.console()


def _accent() -> str:
    from .ui import ACCENT

    return ACCENT


def _metrics_for(context: Optional[str]):
    m = kit.metrics(kit.kube(context))
    return m, (m.label if m else "")


def _me() -> str:
    from .addons import me

    return me()


def _team_on() -> bool:
    from .addons import active

    return active()


def _journal(record: dict, kind: str, words: str) -> None:
    """One journal line per changed Deployment, so the brief and the timeline find it by workload."""
    from backend.harness import journal

    for c in record.get("changes") or []:
        journal.write(kind, words, ref=record["id"], namespace=record["namespace"], workload=c["name"],
                      detail={"words": c.get("words"), "kind": c.get("kind")}, context=record.get("context", ""))

_ENDED = {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone automatically", U.EXPIRED: "time ran out",
          U.FAILED: "the undo failed"}


def _finish(record: dict, status: str, reason: str = "", now: float | None = None) -> dict:
    """Close a change, and say so in the journal."""
    out = U.finish(record, status, reason, now)
    words = _ENDED.get(status, status)
    if reason and status != U.KEPT:
        words = reason if reason.startswith(f"{words} ") else f"{words}: {reason}"
    if status == U.EXPIRED and record.get("reverted") is False:
        words = "time ran out and nothing undid it: " + reason
    _journal(record, f"try.{status}", words)
    from . import slack_post

    slack_post.changed(record.get("id") or "")
    return out

# ── single keys, without Enter ───────────────────────────────────────────────

class Keys:
    """Reads one key at a time from a real terminal; reads nothing when there is none."""

    def __init__(self, enabled: bool) -> None:
        self.enabled, self._old = enabled, None

    def __enter__(self) -> "Keys":
        if self.enabled and sys.platform != "win32":
            try:
                import termios
                import tty

                fd = sys.stdin.fileno()
                self._old = termios.tcgetattr(fd)
                tty.setcbreak(fd)
            except Exception:  # noqa: BLE001
                self.enabled = False
        return self

    def __exit__(self, *exc) -> None:
        if self._old is not None:
            import termios

            with contextlib.suppress(Exception):
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old)

    def poll(self) -> str | None:
        if not self.enabled:
            return None
        return read_key()


def read_key() -> str | None:
    """One pending key press, or None (never waits)."""
    if sys.platform == "win32":
        import msvcrt

        if not msvcrt.kbhit():
            return None
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):  # arrows and function keys come as two characters
            msvcrt.getwch()
            return None
        return ch
    import select

    ready, _, _ = select.select([sys.stdin], [], [], 0)
    if not ready:
        return None
    return os.read(sys.stdin.fileno(), 1).decode("utf-8", "ignore") or None


class _Screen:
    """What is written to a terminal that may be gone at any moment: an undo must not fail because nobody can read about it."""

    def __init__(self, stream) -> None:
        self.real = stream

    def write(self, text: str) -> int:
        with contextlib.suppress(OSError, ValueError):
            self.real.write(text)
        return len(text)

    def flush(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            self.real.flush()

    def __getattr__(self, name: str):
        return getattr(self.__dict__["real"], name)


class _Terminal:
    """Whether the terminal is still there. Work that must be finished is not interrupted when it goes."""

    def __init__(self) -> None:
        self.closed, self.busy = False, False

    def close(self) -> None:
        interrupt, self.closed = not self.closed and not self.busy, True
        if interrupt:
            raise KeyboardInterrupt


@contextlib.contextmanager
def _closed_means_left(terminal: _Terminal) -> Iterator[None]:
    """A window that is closed, an SSH session that drops, a program that is told to end: like a person who leaves."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def leave(signum, frame) -> None:
        terminal.close()

    old = {s: signal.signal(s, leave) for n in ("SIGTERM", "SIGHUP", "SIGBREAK") if (s := getattr(signal, n, None)) is not None}
    streams, over = (sys.stdout, sys.stderr), threading.Event()
    sys.stdout, sys.stderr = _Screen(sys.stdout), _Screen(sys.stderr)
    handler = _on_closed_window(terminal, over)
    try:
        yield
    finally:
        over.set()
        if handler is not None:
            import ctypes

            ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, False)
        sys.stdout, sys.stderr = streams
        for s, was in old.items():
            signal.signal(s, was)


def _on_closed_window(terminal: _Terminal, over: threading.Event):
    """Windows ends a program as soon as it has heard that its window is closed, or five seconds later: hold that answer back until
    the change is undone."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)
        def told(event: int) -> int:
            if event in (2, 5, 6):  # closed, logged off, shut down
                terminal.closed = True
                over.wait(4.8)
            return 0

        return told if ctypes.windll.kernel32.SetConsoleCtrlHandler(told, True) else None
    except Exception:  # noqa: BLE001 - no console at all
        return None


def key_action(key: str | None) -> str | None:
    return {"k": "keep", "K": "keep", "u": "undo", "U": "undo", "+": "extend", "=": "extend",
            "q": "leave", "Q": "leave"}.get(key or "")


# ── the live view ────────────────────────────────────────────────────────────

def _bar(fraction: float, width: int = 24) -> Text:
    fraction = max(0.0, min(1.0, fraction))
    filled = round(fraction * width)
    style = "ok" if fraction > 0.5 else ("change" if fraction > 0.2 else "bad")
    return Text.assemble(("█" * filled, style), ("░" * (width - filled), "muted"))


class TryView:
    """The panel a person watches while a change is on its timer."""

    def __init__(self, record: dict, changes: list[U.Change], before: dict, interactive: bool) -> None:
        self.record, self.changes, self.before, self.interactive = record, changes, before, interactive
        self.health: U.Health | None = None
        self.rules: U.Rules | None = None
        self.note = ""  # one line about what just happened (extended, kept elsewhere...)
        self.auto = True

    def _health_line(self) -> Text:
        h, r = self.health, self.rules
        if h is None:
            return Text("first reading in a few seconds…", style="muted")
        if h.oom_kills:
            return Text("a new pod was OOMKilled", style="bad")
        if h.waiting:
            reason = max(h.waiting, key=h.waiting.get)
            since = r._stuck_since if r and r._stuck_since is not None else h.at
            stuck = h.at - since
            tail = (f"  undoing at {U.human_duration(U.STUCK_SECONDS)} unless it recovers" if self.auto
                    else "  (automatic undo is off)")
            return Text.assemble((f"{h.waiting[reason]} new pod{'s' if h.waiting[reason] > 1 else ''} in {reason} "
                                  f"for {U.human_duration(stuck)}", "bad"), (tail, "muted"))
        if h.progress_deadline:
            return Text("the rollout passed its progress deadline", style="bad")
        worse = [(n, m, c) for (n, m), c in (r._worse.items() if r else []) if c]
        if worse:
            n, m, c = worse[0]
            return Text.assemble((f"{U.metric_label(m)} of {n} is worse than before", "change"),
                                 (f"  {c}/{U.WORSE_READINGS} readings" + ("; undoes at the last" if self.auto else ""),
                                  "muted"))
        done = all(v.get("done") for v in h.rollout.values()) if h.rollout else False
        return Text("healthy so far" if done else "rolling out, nothing wrong so far", style="ok" if done else "muted")

    def __rich__(self):
        rec = self.record
        left = rec["deadline"] - NOW()
        total = max(1.0, rec["deadline"] - rec["armed_at"])
        t = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2))
        t.add_column(style="muted", no_wrap=True, min_width=11)
        t.add_column(overflow="fold")
        for c in self.changes:
            t.add_row("changed", Text.assemble((c.ref, "bold"), "  ", ", ".join(c.words)))
        t.add_row("", "")
        t.add_row("time left", Text.assemble(_bar(left / total), "  ", (U.clock_left(left), "bold")))
        h = self.health
        if h is not None and h.rollout:
            for name, ro in h.rollout.items():
                label = "rollout" if len(h.rollout) == 1 else f"rollout {name}"
                mark = ("✓", "ok") if ro["done"] else ("…", "muted")
                t.add_row(label, Text.assemble(f"{ro['updated']}/{ro['desired']} updated, {ro['available']} available  ",
                                               mark))
        if h is not None:
            t.add_row("restarts", Text(f"{h.restarts} since the change", style="bad" if h.restarts else ""))
            for name in [c.name for c in self.changes]:
                for m in U.WATCHED_METRICS:
                    now_v = (h.metrics.get(name) or {}).get(m)
                    was = (self.before.get(name) or {}).get(m)
                    if now_v is None and was is None:
                        continue
                    label = U.metric_label(m) + (f" {name}" if len(self.changes) > 1 else "")
                    worse = self.rules is not None and self.rules.worse(name, m, now_v)
                    t.add_row(label, Text.assemble((U.fmt_metric(m, now_v), "bad" if worse else "bold"),
                                                   (f"   ({U.fmt_metric(m, was)} before)" if was is not None
                                                    else "   (no reading from before)", "muted")))
        t.add_row("health", self._health_line())
        t.add_row("", "")
        t.add_row("undo", Text(timer_sentence(rec), style="muted"))
        if self.note:
            t.add_row("", Text(self.note, style="accent"))
        if self.interactive:
            keys = Text.assemble(("k", "accent"), " keep   ", ("u", "accent"), " undo now   ", ("+", "accent"),
                                 " 5 more minutes   ", ("q", "accent"), " stop watching")
            t.add_row("", keys)
        return Panel(t, title=f"[accent]undo timer[/] {escape(rec['id'])}", title_align="left",
                     border_style=_accent(), padding=(0, 1))


def _utc(ts: float) -> str:
    """A time as the clock on the wall shows it, like everything else on the screen, and as the cluster's timer has it."""
    here, there = time.strftime("%H:%M", time.localtime(ts)), time.strftime("%H:%M UTC", time.gmtime(ts))
    return there if there.startswith(here) else f"{here} ({there})"


def _timer(rec: dict) -> dict:
    return rec.setdefault("cluster_timer", {})


def _state(rec: dict) -> str:
    timer = _timer(rec)
    return timer.get("state") or (U.PROVEN if timer.get("armed") else NONE)


def _in_cluster(rec: dict) -> bool:
    """Whether something in the cluster may undo this change, as far as its record knows."""
    return _state(rec) in (ARMING, U.CHECKING, U.PROVEN) or bool(_timer(rec).get("cronjobs"))


def _fires(rec: dict) -> str:
    """When the cluster has its turn: at a whole minute, by its own clock."""
    ahead = _timer(rec).get("ahead") or 0.0
    return _utc(U.fires_at(rec["deadline"] + ahead) - ahead)


def _refs(rec: dict) -> str:
    return ", ".join(U.Change.from_dict(c).ref for c in rec.get("changes") or [])


def timer_sentence(rec: dict) -> str:
    timer, here = _timer(rec), _utc(rec["deadline"])
    if timer.get("armed"):
        return f"armed in the cluster: reverts at {_fires(rec)} unless you keep it, even if this terminal closes"
    if _state(rec) in (ARMING, U.CHECKING):
        return f"in the cluster: checking that it works there. Until then keep this terminal open: it reverts at {here}"
    why = timer.get("why_not") or ""
    return f"in this terminal only: reverts at {here} while it stays open" + (f" ({why})" if why else "")


def _look(rec: dict, clients: U.Clients) -> bool:
    """One look at whether the undo has shown that it works in the cluster; True when that has just been settled."""
    timer = _timer(rec)
    if _state(rec) != U.CHECKING:
        return False
    state, why = U.rehearsal(clients, rec["namespace"], rec["id"], NOW() - (timer.get("sent") or 0.0))
    if state == U.TURNED_DOWN:
        state, why = _why_turned_down(rec, clients, why)
    if state == U.CHECKING:
        return False
    timer.update(state=state, armed=state == U.PROVEN, why_not=why)
    if state == U.UNPROVEN and why != U.NO_REHEARSAL:  # nobody may rely on it: it goes, and the terminal does it
        stopped = U.stop_timer(clients, rec["namespace"], rec["id"], timer.get("cronjobs"))
        if stopped.gone and not stopped.left:
            timer["cronjobs"] = []
    U.update(rec["id"], cluster_timer=timer)
    from . import slack_post

    slack_post.changed(rec["id"])  # what the message says about it is settled now
    return True


def _why_turned_down(rec: dict, clients: U.Clients, said: str) -> tuple[str, str]:
    """The undo ran there, and its write was refused without a reason: right when somebody has changed the object since (it would hold
    back, and does work), else it can't do it here."""
    try:
        for c in (U.Change.from_dict(c) for c in rec.get("changes") or []):
            current = _current(rec, c, clients)
            if U.made_again(current, c) or U.edited_since(current, c) or U.is_reverted(current, c):
                return U.PROVEN, ""
    except Exception:  # noqa: BLE001 - it can't be read now: look again
        return U.CHECKING, ""
    return U.UNPROVEN, f"it failed there: {said}"


def _wait_for_proof(rec: dict, clients: U.Clients, most: float = 240.0) -> bool:
    """Wait until it is known whether the cluster can undo it by itself; whether it can."""
    until = min(NOW() + most, rec["deadline"])
    while _state(rec) == U.CHECKING and NOW() < until and not _look(rec, clients):
        SLEEP(1.0)
    return bool(_timer(rec).get("armed"))


def _still_there(rec: dict, clients: U.Clients) -> bool:
    """Whether every part of the timer is still in the cluster and switched on; True as well when that can't be seen."""
    names = _timer(rec).get("cronjobs") or []
    try:
        crons = U.live_crons(clients, rec["namespace"], rec["id"], names)
    except Exception:  # noqa: BLE001
        return True
    return bool(crons) and set(names) <= set(crons) and not any(crons.values())


def _by_hand(rec: dict, names: list[str] | None = None) -> str:
    """The one command that removes the timer, for somebody who may."""
    on = f" --context {shlex.quote(rec['context'])}" if rec.get("context") else ""
    return f"kubectl{on} -n {rec['namespace']} delete cronjob {' '.join(names or _timer(rec).get('cronjobs') or [])}"


def _end_timer(rec: dict, clients: U.Clients, say: Callable[[str], None], patience: float) -> U.Stopped:
    """End the timer in the cluster. An undo that has begun there is waited for, never cut off."""
    if not _in_cluster(rec) and _state(rec) != OFF:
        return U.Stopped()
    names = _timer(rec).get("cronjobs")
    stopped, until = U.stop_timer(clients, rec["namespace"], rec["id"], names), NOW() + patience
    if stopped.begun == "running":
        say("the cluster is undoing it right now: waiting until that is through")
    while stopped.begun == "running" and NOW() < until:
        SLEEP(2.0)
        stopped = U.stop_timer(clients, rec["namespace"], rec["id"], names)
    return stopped


def _as_it_stands(rec: dict, clients: U.Clients) -> tuple[list[str], list[str], list[str]]:
    """(what is still as the command left it or as somebody made it since, what is as before the command, what can't be read)."""
    stands, back, unread = [], [], []
    for c in (U.Change.from_dict(c) for c in rec.get("changes") or []):
        try:
            current = _current(rec, c, clients)
            if U.is_reverted(current, c):
                back.append(c.ref)
                continue
            still, others = U.not_back(current, c)
        except Exception:  # noqa: BLE001 - nothing is claimed about it
            unread.append(c.ref)
            continue
        stands.append(f"{c.ref} ({U._listed(still)})" if others else c.ref)
        back += [f"{c.ref} ({U._listed(others)})"] if others else []
    return stands, back, unread


def _current(rec: dict, c: U.Change, clients: U.Clients) -> dict | None:
    read = U.read_deployment if c.resource == "deployment" else lambda k, ns, name: U.read_other(k, ns, c.resource, name)
    return read(clients, rec["namespace"], c.name)


# ── the commands ─────────────────────────────────────────────────────────────

def _connect(context: Optional[str]) -> U.Clients:
    try:
        return CLIENTS(context)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        kit.fail(exc, context or "")


def _cluster_id(clients) -> str:
    from backend.harness import kube

    return kube.cluster_mark(clients.context or None) if getattr(clients, "api", None) is not None else ""


def _is_its_cluster(rec: dict, clients) -> bool:
    """Is this the cluster the change was made on? A context name may mean another one by now, or on this machine. Only two
    certificate authorities that differ say no: an undo must not be refused over a doubt."""
    made_on = rec.get("cluster") or ""
    here = _cluster_id(clients) if made_on.startswith("ca:") else ""
    return not here.startswith("ca:") or made_on == here


_ELSEWHERE = {"kubectl": ("--kubeconfig", "--server", "-s", "--cluster"), "helm": ("--kubeconfig", "--kube-apiserver")}


def _program(argv: list[str]) -> str:
    return re.split(r"[\\/]", argv[0])[-1].lower().removesuffix(".exe") if argv else ""


def _edits_kubeconfig(argv: list[str]) -> bool:
    """`kubectl config ...` changes the person's kubeconfig, not a cluster: it gets their file as it is."""
    return _program(argv) == "kubectl" and argv[1:2] == ["config"]


def _goes_elsewhere(argv: list[str]) -> str:
    """The option with which a command picks its cluster itself, past what is being watched; empty when there is none."""
    program = _program(argv)
    own = argv[1:argv.index("--")] if "--" in argv else argv[1:]
    if program == "env" and any(tok.startswith("KUBECONFIG=") for tok in own):
        return "KUBECONFIG"
    if program == "kubectl" and any(re.match(r"-s[^-=]", tok) for tok in own):  # -shttps://...
        return "-s"
    return next((o for tok in own for o in _ELSEWHERE.get(program, ()) if tok == o or tok.startswith(f"{o}=")), "")


def _connect_to(rec: dict, force: bool = False) -> U.Clients:
    clients = _connect(rec.get("context") or None)
    if not force and not _is_its_cluster(rec, clients):
        _console().print(f"[red]error:[/] {escape(rec['id'])} was made on another cluster that is also called "
                         f"{escape(rec.get('context') or '?')}. Nothing was done. Choose that cluster with `sniffdog connect`, then "
                         "run this again. If you are sure it is the same cluster: sniffdog try undo --force.")
        raise typer.Exit(1)
    if (made_on := rec.get("cluster") or "").startswith("at:") and made_on != _cluster_id(clients):
        _console().print(f"  [change]▲[/] [muted]{escape(rec.get('context') or 'the cluster')} now has another address than when "
                         "this change was made.[/]")
    return clients


def _read(console, fn, context: str = ""):
    return kit.guarded(fn, context)

def _resolve(argv: list[str]) -> list[str]:
    """The program as Windows needs it (kubectl.exe, helm.cmd...); unchanged elsewhere."""
    from backend.harness import programs

    return [programs.find(argv[0]) or argv[0], *argv[1:]]


def _run(argv: list[str], env: dict, piped: bytes | None) -> int:
    """The person's command, once."""
    if piped is None:
        return subprocess.call(_resolve(argv), env=env)
    return subprocess.run(_resolve(argv), env=env, input=piped).returncode


@contextlib.contextmanager
def _first_ctrl_c_waits(console) -> Iterator[list]:
    """The change is made, and its undo is not armed yet: the first Ctrl-C waits for that, the second one does not."""
    pressed: list[int] = []
    if threading.current_thread() is not threading.main_thread():
        yield pressed
        return

    def press(signum, frame) -> None:
        if pressed:
            raise KeyboardInterrupt
        pressed.append(1)
        console.print("  [muted]arming the undo first, a moment (Ctrl-C again stops that too)[/]")

    old = signal.signal(signal.SIGINT, press)
    try:
        yield pressed
    finally:
        signal.signal(signal.SIGINT, old)


def _this_terminal() -> dict:
    import platform

    return {"pid": os.getpid(), "host": U._print(platform.node())}


def _terminal_gone(rec: dict) -> bool:
    """Whether the terminal that watched this change is known to be closed."""
    from .sandbox_cli import _born

    was = rec.get("terminal") or {}
    return bool(was) and was.get("host") == _this_terminal()["host"] and not _born(was.get("pid"))


def _cluster_can(clients: U.Clients, ns: str, templates: list[dict]) -> str:
    """Why the undo can't be left in the cluster, as far as that can be known before anything is run; "" when nothing speaks
    against it."""
    allowed, missing = U.may_arm(clients, ns)
    if allowed is False:
        return missing
    if clients.api is None:
        return ""
    image = U.kubectl_image(clients.version())
    return U.not_let_in(clients, ns, image, U.where_it_runs(clients, ns, image, templates))


def _helm(argv: list[str]) -> tuple[str, str]:
    """(what a Helm command does, the release it names), "" where that can't be told."""
    words = [a for a in argv[argv.index("helm") + 1 if "helm" in argv else 1:] if not a.startswith("-")]
    verb = next((w for w in words if w in ("install", "upgrade", "uninstall", "delete", "del", "un", "rollback")), "")
    spoken = words[words.index(verb) + 1:][:1] if verb in words else []
    return verb, spoken[0] if spoken and re.fullmatch(r"[a-z0-9][a-z0-9-]*", spoken[0]) else ""


def _releases(c: U.Change, after: dict) -> set[str]:
    """The Helm releases that a changed object belongs or belonged to."""
    objects = [o for o in ((c.before or {}).get("object"), (after.get(c.ref) or {}).get("object")) if o]
    return {n for o in objects if (n := ((o.get("metadata") or {}).get("annotations") or {}).get("meta.helm.sh/release-name"))}


def _its_own(changes: list[U.Change], will: R.Reach, release: str, after: dict) -> tuple[list[U.Change], list[U.Change]]:
    """(what the command changed, what somebody else changed in the same moment), as far as that can be told apart."""
    if will.known and not will.more:
        named = {(t.kind, t.name) for t in will.objects}
        mine = [c for c in changes if (U.KINDS[c.resource][3], c.name) in named]
    elif release and any(release in _releases(c, after) for c in changes):
        mine = [c for c in changes if release in _releases(c, after)]
    else:
        mine = changes
    return mine, [c for c in changes if c not in mine]


def _helm_words(argv: list[str], ns: str, changes: list[U.Change], after: dict) -> str:
    """What makes the undo complete for Helm, which keeps a record of its own."""
    verb, spoken = _helm(argv)
    named = {r for c in changes for r in _releases(c, after)}
    release = named.pop() if len(named) == 1 else spoken or "<release>"
    first = verb == "install" or verb == "upgrade" and {"-i", "--install"} & set(argv) and changes and all(
        c.kind == "created" for c in changes)
    if verb in ("uninstall", "delete", "del", "un") and "--keep-history" not in argv:
        return ("This puts the objects back, not Helm's own record of the release. That is gone, and `helm rollback` can't bring it "
                "back: `helm install` makes it a release again.")
    return (f"Helm's own record is not changed by this; `helm {'uninstall' if first else 'rollback'} {release} -n {ns}` is the complete "
            "undo.")


def _say_error(console, words: str, code: int) -> None:
    console.print(f"[red]error:[/] {words}")
    raise typer.Exit(code)


def _telemetry(outcome: str, cluster_timer: bool, detached: bool) -> None:
    from . import telemetry

    telemetry.event("try", outcome=outcome, cluster_timer=cluster_timer, detached=detached)


def try_cmd(
    command: Optional[list[str]] = typer.Argument(None, metavar="[-- COMMAND... | keep [ID] | undo [ID]]", autocompletion=suggest.shell_try,
                                                 help="the command that makes the change; or keep/undo a change; "
                                                      "nothing lists recent changes"),
    for_: str = typer.Option("10m", "--for", help="how long until it reverts unless kept: 90s, 10m, 2h (1m to 24h)"),
    namespace: Optional[str] = typer.Option(None, "--namespace", "-n",
                                            autocompletion=suggest.shell_namespaces,
                                            help="where to look for changes (default: where the command works, as far "
                                                 "as kubectl can say, else its -n or the context's namespace)"),
    detach: bool = typer.Option(False, "--detach", help="return as soon as the undo is armed in the cluster (for scripts and "
                                                        "agents)"),
    no_auto: bool = typer.Option(False, "--no-auto", help="only the timer: never undo because of health"),
    no_cluster_timer: bool = typer.Option(False, "--no-cluster-timer",
                                          help="keep the timer in this terminal only (nothing is created in the "
                                               "cluster)"),
    force: bool = typer.Option(False, "--force", help="with undo: undo even though it was changed again since"),
    as_json: bool = typer.Option(False, "--json", help="with no command: recent changes as JSON"),
):
    """Make a change with an undo timer: it reverts by itself unless you keep it.

    sniffdog try -- kubectl -n shop set env deploy/checkout POOL_SIZE=40   (run it, watch it, k keeps, u undoes)
    sniffdog try                    (recent changes and what became of them)
    sniffdog try keep [ID]          (keep one; a person, at a terminal)
    sniffdog try undo [ID]          (undo one now; anyone, agents included)
    """
    console = _console()
    argv = [a for a in command if a != "--"] if command and command[0] == "--" else list(command or [])
    if not argv:
        return changes_cmd(as_json=as_json, limit=20)
    rest = [a for a in argv[1:] if a != "--force"]
    if argv[0] in ("keep", "undo") and ("--help" in argv or "-h" in argv):
        doc = (keep if argv[0] == "keep" else undo_cmd).__doc__ or ""
        console.print(f"[bold]sniffdog try {argv[0]} [ID][/]" + (" [--force]" if argv[0] == "undo" else "")
                      + f"\n\n{escape(doc.strip())}" + ("" if "Left out, ID" in doc else "\n\nLeft out, ID is your change on a timer (with "
                                                        "several, you pick one). Tab completes the ids."))
        return
    if argv[0] in ("keep", "undo") and len(rest) <= 1:
        change_id = rest[0] if rest else None
        return keep(change_id) if argv[0] == "keep" else undo_cmd(change_id, force=force or "--force" in argv)
    seconds = kit.duration(for_, U.MIN_SECONDS, U.MAX_SECONDS)
    if option := _goes_elsewhere(argv):
        console.print(f"[red]error:[/] {option} sends the command to a cluster that the undo timer is not watching. Nothing was "
                      "run. Choose the cluster with `sniffdog connect` (or name it with --context), then leave that option out.")
        raise typer.Exit(2)
    target = U.command_target(argv)
    if target["all_namespaces"] and not namespace:
        console.print("[red]error:[/] the command works on every namespace, and the undo timer watches one. Run it "
                      "per namespace, or say which one with --namespace.")
        raise typer.Exit(2)
    ctx = target["context"]
    clients = _connect(ctx)
    ns = namespace or target["namespace"] or U.default_namespace(ctx)
    shown = U.mask_command(argv)
    if detach and no_cluster_timer:
        console.print("[red]error:[/] --detach with --no-cluster-timer would leave nothing to undo the change. "
                      "Nothing was run.")
        raise typer.Exit(2)

    from backend.harness import kube

    piped = sys.stdin.buffer.read() if R.reads_stdin(argv) else None  # once, for the question and for the command
    with kube.env_on("" if _edits_kubeconfig(argv) else clients.context) as env:  # the cluster that is watched, whatever kubectl's own current context is
        will = R.foresee(argv, env, clients, ns, piped, lambda ask, **kw: subprocess.run(_resolve(ask), **kw))
        ns = _where(console, argv, will, ns)

        try:
            before = _read(console, lambda: U.snapshot(U.list_deployments(clients, ns)), clients.context)
            before_other = _read(console, lambda: U.snapshot_others(clients, ns), clients.context)
        except typer.Exit:
            console.print(f"  Nothing was run: sniffdog looked in {escape(ns)}. If the command works in another namespace, name it with "
                          "sniffdog try --namespace.")
            raise
        if busy := _under_test(will, before, before_other, U.in_cluster_time(clients.api, NOW())):
            _say_error(console, escape(busy.format(ns=ns)), 1)
        claims = None if will.reads else volumes.read(clients, ns)
        if lost := _takes_disks(argv, will, ns, before, before_other, claims):
            _say_error(console, escape(lost), 2)
        templates = [t for e in (*before.values(), *(o["object"].get("spec") or {} for o in before_other.values())) if (t := e.get("template"))]
        cannot = "--no-cluster-timer" if no_cluster_timer else "" if will.reads else _cluster_can(clients, ns, templates)
        if detach and cannot:
            _say_error(console, f"--detach needs the undo timer in the cluster, and {escape(cannot)}. Nothing was run. Run without "
                                "--detach to keep the timer in this terminal.", 1)
        usual = {} if will.known else R.survey(clients, ns)
        metrics, prom_label = (None, "") if detach else _metrics_for(ctx)
        named = U.named_deployments(argv) or (list(before) if len(before) <= 6 else [])
        watcher_pre = U.Watcher(clients, ns, [], NOW(), metrics)
        levels = watcher_pre.baseline([n for n in named if n in before]) if metrics else {}

        on = f"[muted] on [/]{escape(clients.context)}" if clients.context else ""
        console.print(f"  [muted]running[/]{on}  {escape(shown)}")
        started = NOW()
        try:
            code = _run(argv, env, piped)
        except FileNotFoundError:
            console.print(f"[red]error:[/] {escape(argv[0])} was not found on PATH. Nothing ran, nothing changed.")
            raise typer.Exit(127) from None
        except KeyboardInterrupt:
            code = 130

    record: dict = {}
    changes: list[U.Change] = []
    with _first_ctrl_c_waits(console) as pressed:
        try:
            after, after_other = _read_after(console, clients, ns)
            changes = U.diff(before, after) + U.diff_others(before_other, after_other)
            # what it did besides, to things that can't be put back
            also = R.became(clients, will, ns) if will.known else R.moved(usual, R.survey(clients, ns))
            found = {**{f"deployment/{n}": e for n, e in after.items()}, **{f"{r}/{n}": e for (r, n), e in after_other.items()}}
            changes, theirs = _its_own(changes, will, _helm(argv)[1] if target["helm"] else "", found)
            helm = _helm_words(argv, ns, changes, found) if target["helm"] else ""
            changes, no_disk = _without_lost_disks(changes, before, before_other, after_other, claims, lambda: volumes.read(clients, ns))
            also += no_disk
            if not changes:
                return _nothing_to_undo(console, shown, code, ns, will, also, helm, detach, theirs)

            # a changed ConfigMap reaches its readers when they restart: watch the Deployments that read it
            readers = sorted({d for c in changes if c.resource == "configmap"
                              for d in U.dependents(c.name, [{"metadata": {"name": n}, "spec": {"template": e["template"]}}
                                                             for n, e in after.items()])})
            # metrics of what changed but was not named: read now, before new pods take traffic (the windows lag)
            if metrics:
                missing = [n for n in [c.name for c in changes if c.resource == "deployment" and c.kind != "deleted"] + readers
                           if n not in levels]
                levels.update(watcher_pre.baseline(missing))
            rid = U.new_id()
            now = NOW()
            record = {"id": rid, "created": started, "armed_at": now, "deadline": now + seconds, "seconds": seconds,
                      "command": shown, "namespace": ns, "context": clients.context or ctx or "", "status": U.ARMED,
                      "cluster": _cluster_id(clients),
                      "reason": "", "exit_code": code, "detached": detach, "auto": not no_auto, "helm": target["helm"],
                      "changes": [c.to_dict() for c in changes], "before_metrics": levels,
                      "after_generation": {n: e.get("generation") for n, e in after.items()
                                           if n in {c.name for c in changes}},
                      "cluster_timer": {"armed": False, "state": NONE if cannot else ARMING, "why_not": cannot, "objects": [], "cronjobs": []},
                      "watch_also": readers, "also": also, "helm_note": helm, "terminal": _this_terminal()}
            U.save(record)  # before it is armed: a terminal that dies now must not leave a change nobody knows of
            if not cannot:
                _arm(record, changes, clients, shown, [e["template"] for e in after.values()] + templates)
        except KeyboardInterrupt:
            pressed.append(1)
            if not record:
                console.print(f"  [bad]stopped before sniffdog had seen what the command changed[/]: there is no undo for it. Look at {escape(ns)}.")
                raise typer.Exit(130) from None
            _timer(record).update(state=NONE, why_not="stopped while it was being armed")
            U.save(record)
    try:  # the channel hears about it, with Keep / Undo (best effort: never fails the change)
        from . import slack

        slack.post_change(record)
    except Exception:  # noqa: BLE001
        pass
    _journal(record, "try.armed", f"{shown}: " + "; ".join(f"{c.ref} {', '.join(c.words)}" for c in changes) + " (on an undo timer)")

    mark = "[ok]✓[/]" if code == 0 else f"[change]⚠[/] [muted](the command failed with exit {code}, but it " \
                                        "changed something)[/]"
    console.print(f"  {mark} ran  [muted]{escape(shown)}[/]")
    for c in changes:
        console.print(f"  [change]changed[/]  {escape(c.ref)}   {escape(', '.join(c.words))}")
    if also:
        console.print(f"  [bad]no undo for[/] {escape(', '.join(also))}: [muted]an undo leaves that as it is now[/]")
    _tell_theirs(console, theirs)
    if not will.known and not target["helm"]:
        console.print(f"  [muted]only {escape(ns)} was looked at, and whatever changed there meanwhile counts as this command's. What it "
                      "did elsewhere, there is no undo for.[/]")
    if readers:
        console.print(f"  [muted]watching {escape(', '.join(readers))}, which read the changed ConfigMap (they see it "
                      "when their pods restart)[/]")
    if helm:
        console.print(f"  [muted]{escape(helm)}[/]")
    console.print(f"  [muted]undo {escape(timer_sentence(record))}.[/]")

    if pressed:
        outcome = conclude(record, changes, clients, "leave", "")
        _telemetry(outcome, bool(_timer(record).get("armed")), detach)
        raise typer.Exit(130)
    if detach:
        proven = _wait_for_proof(record, clients)
        console.print(f"  [muted]undo {escape(timer_sentence(record))}.[/]")
        if proven:
            console.print(f"\n  id        [bold]{rid}[/]")
            console.print(f"  keep it   [accent]sniffdog try keep {rid}[/]   [muted]a person, at a terminal[/]")
            console.print(f"  undo now  [accent]sniffdog try undo {rid}[/]")
            console.print("  [muted]Detached, so nothing watches its health; only the timer guards it.[/]")
            _telemetry("detached", True, True)
            return
        console.print("  [bad]so this terminal stays and keeps the timer instead of detaching[/]: keep this terminal open.")

    outcome = watch(record, changes, clients, metrics, prom_label, auto=not no_auto)
    _telemetry({"late": U.EXPIRED, "off": U.KEPT}.get(outcome, outcome), bool(_timer(record).get("armed")), detach)
    if outcome in (U.AUTO_UNDONE,):
        raise typer.Exit(3)
    if outcome in ("late", U.ARMED):  # the person wanted to keep it, and it is not kept
        raise typer.Exit(1)


def _disks(names: list[str]) -> str:
    return f"disk{'s' if len(names) > 1 else ''} {U._listed(names)}"


def _takes_disks(argv: list[str], will: R.Reach, ns: str, before: dict, before_other: dict, claims: dict | None) -> str:
    """Why this command is not run on an undo timer: it deletes disks, by name or together with what they belong to, and what was on
    them can't be put back. "" when it is not known to."""
    were = {**{("deployment", n): e for n, e in before.items()}, **before_other}
    kind_of = {kind: resource for resource, (_, _, _, kind) in U.KINDS.items()}
    helm, release = _helm(argv)
    gone, setting = [], ""
    if will.deletes:
        gone = [t.ref for t in will.objects if t.kind in ("PersistentVolumeClaim", "PersistentVolume")]
    elif not will.known and release and helm in ("uninstall", "delete", "del", "un"):
        gone = [f"persistentvolumeclaim/{n}" for n, c in (claims or {}).items() if c.release == release]
    said = [f"this deletes {U._listed(gone)}"] if gone else []
    for (resource, name), entry in were.items():
        obj, t = entry["object"], next((t for t in will.objects if kind_of.get(t.kind) == resource and t.name == name and t.namespace in ("", ns)), None)
        mine = ((obj.get("metadata") or {}).get("annotations") or {}).get(volumes.RELEASE) == release if helm and release else False
        if t is not None and will.deletes and not will.orphans or mine and helm in ("uninstall", "delete", "del", "un"):
            if lost := volumes.gone_with(obj, entry.get("uid", ""), claims):
                said.append(f"this deletes {resource}/{name} and, with it, its {_disks(lost)}")
                setting = setting or volumes.DELETED * (resource == "statefulset")
        elif t is not None and resource == "statefulset" and t.pods is not None and (
                lost := volumes.gone_with_pods(obj, t.pods, claims, entry.get("uid", ""))):
            said.append(f"this takes pods away from {resource}/{name} and, with them, the {_disks(lost)}")
            setting = volumes.SCALED
    if not said:
        return ""
    return (f"{'; '.join(said)}. No undo brings back what is on a disk, so nothing was run. " + (
        f"To keep them, set {setting} in its persistentVolumeClaimRetentionPolicy to Retain first. " if setting else "")
            + "If they may go, run it without sniffdog.")


def _without_lost_disks(changes: list[U.Change], before: dict, before_other: dict, after_other: dict, claims: dict | None,
                        read: Callable[[], dict | None]) -> tuple[list[U.Change], list[str]]:
    """(the changes that an undo really puts back, what it can't because of disks, in words). For commands that could not say before
    what they delete: a database that comes back with empty disks is not back."""
    kept, also = [], []
    for c in changes:
        was, new = (before if c.resource == "deployment" else before_other), after_other.get((c.resource, c.name))
        entry = was.get(c.name if c.resource == "deployment" else (c.resource, c.name)) or {}
        old, uid = entry.get("object") or {}, entry.get("uid", "")
        replaced = c.kind == "changed" and new is not None and new["uid"] != uid
        went = volumes.gone_with(old, uid, claims) if c.kind == "deleted" or replaced else []
        if went:
            went = volumes.still_lost(went, uid, claims, read())
        if went and c.kind == "deleted":
            also.append(f"{c.ref} (its {_disks(went)} went with it, and it would come back empty)")
            continue
        if went:
            also.append(f"what was on the {_disks(went)} of the {c.ref} before")
        if c.resource == "statefulset" and new is not None:
            there, more = new["object"], int((new["object"].get("spec") or {}).get("replicas") or 0)
            if c.kind == "created" and (found := volumes.found_by(there, claims)):
                also.append(f"{c.ref} (an undo would delete its {_disks(found)}, "
                            + ("which it has found here)" if claims is not None else "and whether they were here before can't be seen)"))
                continue
            if c.kind == "changed" and not replaced and (found := volumes.found_by_more(old, more, claims)):
                also.append(f"{c.ref} (an undo would delete the {_disks(found)}, which its new pods "
                            + ("have found here)" if claims is not None else "may have found here)"))
                continue
            if c.kind == "changed" and (went := volumes.gone_with_pods({**there, "spec": {**there["spec"], "replicas": (old.get("spec") or {}).get("replicas")}},
                                                                       more, claims, uid)):
                also.append(f"what was on the {_disks(went)}, deleted with the pods they belonged to")
        kept.append(c)
    return kept, also


def _under_test(will: R.Reach, before: dict, before_other: dict, now: float) -> str:
    """Why this command has to wait: a test of ours has a change on some pods of a workload that it may touch. An undo puts back how
    things are now, and would ship that change to all of them before anybody knows whether it helps. "" when nothing is in the way."""
    from backend.harness import kinds
    from backend.harness.parts import MARK, read_mark

    certain = will.known and not will.more
    for (resource, name), entry in {**{("deployment", n): e for n, e in before.items()}, **before_other}.items():
        mark = ((entry["object"].get("metadata") or {}).get("annotations") or {}).get(MARK)
        if not mark or 0 < read_mark(mark)[1] < now - 600:  # that test is long over, and nobody could take its mark off
            continue
        if not certain or any(t.kind == U.KINDS[resource][3] and t.name in ("", name) and t.changes is not False for t in will.objects):
            what = kinds.where("{ns}", kinds.target(resource, name))
            return (("" if certain else "the command can't say beforehand what it touches, and ") + f"{what} is being tested right now ("
                    + mark.replace("{", "").replace("}", "") + "). Nothing was run: an undo would bring that change back with it. Run this again "
                    "when the test is over. If the fix is only waiting to be shipped, `sniffdog review` ends that")
    return ""


def _read_after(console, clients: U.Clients, ns: str) -> tuple[dict, dict]:
    """How things are after the command. It has run, so a connection that breaks now is given some time."""
    for left in range(8, -1, -1):
        try:
            return U.snapshot(U.list_deployments(clients, ns)), U.snapshot_others(clients, ns)
        except Exception as exc:  # noqa: BLE001
            if left:
                SLEEP(3.0)
                continue
            console.print(f"  [bad]the command ran, and what it changed can't be read: there is no undo for it.[/] Look at {escape(ns)} yourself.")
            kit.fail(exc, clients.context)
    raise AssertionError("not reached")


def _where(console, argv: list[str], will: R.Reach, ns: str) -> str:
    """The namespace to watch: where the command really changes something. Stops before anything is run when there is no undo
    for what it does."""
    if not will.known or will.reads:
        return ns
    spaces, others = will.namespaces(), will.uncovered()
    deletes = R.program(argv) == "kubectl" and "delete" in argv
    if doomed := [t.name for t in others if t.kind == "Namespace"] if deletes else []:
        _say_error(console, f"this deletes the namespace {escape(', '.join(doomed))} with everything in it, and an undo timer can't "
                            "bring that back. Nothing was run.", 2)
    if len(spaces) > 1:
        _say_error(console, f"this changes things in {escape(U._listed(spaces))}, and one undo timer covers one namespace. Nothing was "
                            "run. Run it for one namespace at a time.", 2)
    if others and not spaces:
        _say_error(console, f"there is no undo for {escape(U._listed([t.ref for t in others], 5))}. {U.COVERAGE} Nothing was run. If you "
                            "want it anyway, run it without sniffdog.", 2)
    if spaces and spaces[0] != ns:
        console.print(f"  [muted]the command works in {escape(spaces[0])}, so that is what is watched[/]")
        return spaces[0]
    return ns


def _tell_theirs(console, theirs: list[U.Change]) -> None:
    if theirs:
        console.print("  [muted]changed meanwhile by somebody else, and left alone: "
                      f"{escape(', '.join(f'{c.ref} ({U._listed(c.words)})' for c in theirs))}[/]")


def _nothing_to_undo(console, shown: str, code: int, ns: str, will: R.Reach, also: list[str], helm: str, detach: bool,
                     theirs: list[U.Change]) -> None:
    """The command changed nothing that can be put back. What it did besides, or that nobody can know, is said."""
    if code != 0:
        console.print(f"  [bad]✗[/] the command failed (exit {code})")
    else:
        console.print(f"  [ok]✓[/] ran  [muted]{escape(shown)}[/]")
    if also:
        console.print(f"  [bad]no undo for[/] {escape(', '.join(also))}. [muted]{U.COVERAGE}[/]")
    elif will.known:
        console.print("  nothing to undo: the command changed nothing.")
    else:
        console.print(f"  sniffdog sees no change in [bold]{escape(ns)}[/], so there is nothing for it to undo. [muted]{U.COVERAGE} What "
                      "else this command did, here or elsewhere, it can't see, and there is no undo for that.[/]")
    _tell_theirs(console, theirs)
    if helm:
        console.print(f"  [muted]{escape(helm)}[/]")
    _telemetry(U.FAILED if code else U.NO_CHANGE, False, detach)
    if code:
        raise typer.Exit(code)


def _arm(record: dict, changes: list[U.Change], clients: U.Clients, shown: str, templates: list[dict]) -> None:
    """Leave the undo in the cluster, and send its trial run after it."""
    timer = _timer(record)
    timer["ahead"] = U.clock_ahead(clients)

    def planned(names: list[str]) -> None:
        timer["cronjobs"] = names
        U.save(record)

    made, why, objects = U.arm_cluster_timer(clients, record["id"], record["namespace"], changes, record["deadline"] + timer["ahead"],
                                             shown, templates, planned)
    timer.update(state=U.CHECKING if made else NONE, why_not=why, objects=objects, sent=NOW(),
                 cronjobs=[o.split("/", 1)[1] for o in objects if o.startswith("CronJob/")])
    U.save(record)


def watch(record: dict, changes: list[U.Change], clients: U.Clients, metrics, prom_label: str, *, auto: bool) -> str:
    """Watch until kept, undone or out of time; returns the outcome."""
    from .cli import _can_prompt

    console = _console()
    ns = record["namespace"]
    watcher = U.Watcher(clients, ns, changes, record["armed_at"], metrics, also=record.get("watch_also"))
    view = TryView(record, changes, record.get("before_metrics") or {}, interactive=_can_prompt())
    view.rules, view.auto = U.Rules(record.get("before_metrics") or {}), auto
    if not metrics:
        console.print("  [muted]no Prometheus to read: watching the rollout, restarts and OOM kills, not error rate or "
                      "latency[/]")
    elif prom_label:
        console.print(f"  [muted]metrics from {escape(prom_label)}[/]")
    next_read = 0.0

    def tick() -> tuple[str | None, str]:
        nonlocal next_read
        now = NOW()
        stored = U.load(record["id"]) or record
        if stored.get("status") != U.ARMED:
            return "elsewhere", stored.get("status", "")
        if stored.get("deadline") != record["deadline"]:
            record["deadline"] = stored["deadline"]
        if now >= next_read:
            next_read = now + POLL_SECONDS
            if ended_elsewhere(record, clients):
                return "elsewhere", record["status"]
            if _look(record, clients):
                proven = _timer(record).get("armed")
                view.note = ("the cluster has shown that it can undo this by itself: you may close this terminal" if proven
                             else "the cluster can't undo this by itself: keep this terminal open")
                if not view.interactive:
                    console.print(f"  [muted]undo {escape(timer_sentence(record))}.[/]"
                                  + ("" if proven else " [bad]keep this terminal open[/]"))
            try:
                view.health = watcher.read(now)
            except Exception as exc:  # noqa: BLE001 - one failed read is not a reason to undo
                view.note = f"could not read the cluster this time ({U._first_line(exc)})"
            else:
                why = view.rules.check(view.health)
                if why and auto:
                    return "auto", why
        if now >= record["deadline"]:
            last = U.load(record["id"], fresh=True) or record  # a teammate may have kept it a second ago
            if last.get("status") != U.ARMED:
                return "elsewhere", last.get("status", "")
            return "expired", "nobody kept it before the deadline"
        return None, ""

    terminal = _Terminal()
    with _closed_means_left(terminal):
        action, reason = _until_something_happens(console, record, view, clients, tick, terminal)
        terminal.busy = True
        return conclude(record, changes, clients, action, reason, terminal)


def _until_something_happens(console, record: dict, view: TryView, clients: U.Clients, tick: Callable[[], tuple[str | None, str]],
                             terminal: _Terminal) -> tuple[str | None, str]:
    """Look, and listen for keys, until the change is kept, undone or left alone, or its time is up: (what, why)."""
    action, reason, last_line = None, "", 0.0
    try:
        if view.interactive:
            from rich.live import Live

            with Keys(True) as keys, Live(view, console=console, refresh_per_second=4, transient=False) as live:
                while action is None:
                    act = key_action(keys.poll())
                    if act == "keep":
                        action, reason = "keep", ""
                        break
                    if act == "undo":
                        action, reason = "undo", "undone by you"
                        break
                    if act == "leave":
                        action = "leave"
                        break
                    if act == "extend":
                        view.note = extend(record, U.EXTEND_SECONDS, clients)
                    action, reason = ("leave", "") if terminal.closed else tick()
                    live.update(view)
                    SLEEP(0.1)
        else:
            while action is None:
                action, reason = ("leave", "") if terminal.closed else tick()
                now = NOW()
                if action is None and now - last_line >= 30:
                    last_line = now
                    console.print("  " + plain_line(record, view))
                SLEEP(1.0)
    except KeyboardInterrupt:
        action = "leave"
    return action, reason


def plain_line(record: dict, view: TryView) -> str:
    h = view.health
    parts = [f"{U.clock_left(record['deadline'] - NOW())} left"]
    if h is not None:
        for name, ro in h.rollout.items():
            parts.append(f"{name} {ro['updated']}/{ro['desired']} updated")
        parts.append(f"restarts {h.restarts}")
        for name, ms in h.metrics.items():
            for m, v in ms.items():
                was = (view.before.get(name) or {}).get(m)
                parts.append(f"{U.metric_label(m)} {U.fmt_metric(m, v)}"
                             + (f" ({U.fmt_metric(m, was)} before)" if was is not None else ""))
    return " · ".join(parts)


def extend(record: dict, seconds: int, clients: U.Clients) -> str:
    """Give it more time, if the cluster takes it; what to tell the person."""
    timer, old = _timer(record), record["deadline"]
    new = min(old + seconds, record["armed_at"] + U.MAX_SECONDS)
    still = f"it still reverts at {_fires(record) if _in_cluster(record) else _utc(old)}"
    if new <= old:
        return f"no more time: {still}, {U.human_duration(U.MAX_SECONDS)} is the most"
    if _in_cluster(record):
        ahead = timer.get("ahead") or 0.0
        if why := U.move_timer(clients, record["namespace"], record["id"], timer.get("cronjobs") or [], old + ahead, new + ahead):
            return f"no more time: {still} (the timer in the cluster can't be moved: {why})"
    record["deadline"] = new
    U.update(record["id"], deadline=new)
    return f"+{U.human_duration(new - old)}: now reverts at {_fires(record) if timer.get('armed') else _utc(new)}"


# ── keeping ──────────────────────────────────────────────────────────────────

def keep_change(record: dict, clients: U.Clients, by: str = "a person",
                say: Callable[[str], None] = lambda words: None) -> tuple[str, str, list[str]]:
    """Keep a change: ("kept" | "off" | "late" | "armed", the sentence, what else to say).

    It is kept once nothing in the cluster can undo it any more, and not before somebody has looked. "off": the timer is only
    switched off, this account may not delete it. "late": it had been put back already. "armed": the timer is still there, and
    will put it back."""
    timer, refs, due = _timer(record), _refs(record), NOW() >= record["deadline"]
    stopped = _end_timer(record, clients, say, patience=120.0)
    if stopped.begun == "running":
        return U.ARMED, "the cluster began to undo it before you kept it, and is not through yet", ["sniffdog try shows what becomes of it"]
    stands, back, unread = _as_it_stands(record, clients)
    if back and not stands and not unread:
        by_timer = stopped.begun == "done" or due and _in_cluster(record) and not stopped.begun
        record["reverted"] = True
        _finish(record, U.EXPIRED if by_timer else U.UNDONE,
                "reverted by the cluster timer" if by_timer else "it was as before the command when somebody wanted to keep it", NOW())
        return "late", (f"the undo timer had already put {refs} back" if by_timer else f"{refs} is already back as it was before the command"), [
            "run your command again if you want it"]
    if not stopped.gone:
        timer["stuck"] = stopped.why
        U.update(record["id"], cluster_timer=timer)
        return U.ARMED, f"its undo timer is still armed in the cluster and puts {refs} back at {_fires(record)}", [
            f"it could not be removed: {stopped.why}", f"somebody who may can remove it: {_by_hand(record, stopped.left)}"]
    kept = f"{', '.join(stands)} stays as it is" if stands else f"nothing undoes {', '.join(unread) or refs} any more"
    more = [f"{', '.join(back)} had been put back before that"] if back else []
    more += [f"{', '.join(unread)} could not be looked at just now"] if unread else []
    if stopped.left:
        timer.update(state=OFF, armed=False, why_not=stopped.why, cronjobs=stopped.left)
        U.update(record["id"], cluster_timer=timer)
        return "off", f"{kept}: its undo timer is switched off, but it could not be removed ({stopped.why})", [
            *more, f"somebody who may can remove it: {_by_hand(record)}"]
    there = _in_cluster(record)
    if not there and not due and record.get("by") not in (_me(), None):
        more.append(f"its timer is in the terminal of @{record['by']}, which hears of this within seconds if it is online")
    timer.pop("stuck", None)
    timer.update(state=NONE, armed=False, cronjobs=[])
    _finish(record, U.KEPT, f"kept by {by}", NOW())
    return U.KEPT, f"{kept}." + (" The undo timer is gone from the cluster." if there else ""), more


def ended_elsewhere(record: dict, clients: U.Clients) -> bool:
    """Somebody kept or undid it from another computer (a button in Slack that reached that one): it ends here as they wanted, by the
    same functions as at this terminal. True when that is so."""
    if not _in_cluster(record):
        return False
    how, who = U.ended_elsewhere(clients, record["namespace"], record["id"])
    if how == "kept":
        keep_change(record, clients, by=who)
    elif how == "undone":
        _end_timer(record, clients, lambda words: None, patience=20.0)
        _timer(record).update(state=NONE, armed=False, cronjobs=[])
        record["reverted"] = True
        _finish(record, U.UNDONE, f"undone by {who}", NOW())
    return record.get("status") != U.ARMED


def _tell_kept(console, record: dict, result: tuple[str, str, list[str]]) -> None:
    how, words, more = result
    mark = {U.KEPT: "[ok]✓ kept[/]", "off": "[change]▲[/]", "late": "[change]too late[/]"}.get(how, "[bad]✗ not kept[/]")
    console.print(f"  {mark} {escape(record['id'])}: {escape(words)}")
    for line in more:
        console.print(f"    {escape(line)}")


def conclude(record: dict, changes: list[U.Change], clients: U.Clients, action: str | None, reason: str,
             terminal: _Terminal | None = None) -> str:
    console = _console()
    rid, ns = record["id"], record["namespace"]
    timer = _timer(record)
    if action == "elsewhere":
        stored = U.load(rid) or {}
        status = stored.get("status", reason)
        words = {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone", U.EXPIRED: "reverted"}.get(status, status)
        who = stored.get("updated_by")
        where = f"by @{who}" if who and who != _me() else "from another terminal"
        if str(stored.get("reason") or "").endswith(" in Slack"):
            words, where = "", stored["reason"]
        console.print(f"  [accent]{escape(rid)}[/] was {f'{words} ' if words else ''}{escape(where)}.")
        return status
    if action == "keep":
        from .cli import _require_person

        _require_person("keeping a change")
        result = keep_change(record, clients, say=lambda words: console.print(f"  [muted]{escape(words)}[/]"))
        _tell_kept(console, record, result)
        return result[0]
    if action == "leave":
        terminal = terminal or _Terminal()
        if _state(record) == U.CHECKING and not terminal.closed:
            console.print("  a moment: the cluster is still showing whether it can undo this by itself [muted](Ctrl-C: undo it now)[/]")
            terminal.busy = False
            with contextlib.suppress(KeyboardInterrupt):
                _wait_for_proof(record, clients)
            terminal.busy = True
        if timer.get("armed") and _still_there(record, clients):
            console.print(f"  [muted]stopped watching.[/] {escape(rid)} is armed in the cluster: it reverts at "
                          f"{_fires(record)} unless you run [accent]sniffdog try keep {rid}[/]. "
                          f"Undo now with [accent]sniffdog try undo {rid}[/].")
            return "left"
        why = "its timer is gone from the cluster" if timer.get("armed") else timer.get("why_not") or "no timer in the cluster"
        console.print(f"  [change]stopped watching, and nothing else guards this change[/] ({escape(why)}), so it is undone now.")
        action, reason = "undo", "watching stopped, and only this terminal could undo it"
    if action == "expired" and _in_cluster(record) and NOW() > record["deadline"] + 120:
        # this machine slept, and the cluster had its turn: what is there now may be somebody's new change
        now = reconcile(record, lambda r: clients)
        console.print(f"  the time was up while this terminal was asleep. {escape(rid)}: {escape(_outcome_words(now))}"
                      + (f" ({escape(now['reason'])})" if now.get("reason") else ""))
        return now.get("status") if now.get("reverted", True) else U.FAILED
    status = {"undo": U.UNDONE, "auto": U.AUTO_UNDONE, "expired": U.EXPIRED}.get(action or "", U.UNDONE)
    ok, lines = undo_all(record, changes, clients, say=lambda words: console.print(f"  [muted]{escape(words)}[/]"))
    if record.pop("cluster_does_it", False):
        U.save(record)
        console.print(_card(record, "not undone from here", "bad", "The cluster does it by itself:", lines,
                            next_step=f"sniffdog try undo {rid}", next_note="to try again before that"))
        return U.ARMED
    record["reverted"] = ok
    _finish(record, status if ok else U.FAILED, reason if ok else "the undo did not finish: " + "; ".join(lines), NOW())
    title = {U.AUTO_UNDONE: "undone automatically", U.EXPIRED: "undone: time ran out", U.UNDONE: "undone"}[status]
    if not ok:
        over = (" (--force also throws away what was changed since)"
                if any("changed again since" in line and "--force" not in line for line in lines) else "")
        console.print(_card(record, "undo failed", "bad", "Some of it could not be put back:", lines,
                            next_step=f"check with kubectl -n {ns} get deploy, then sniffdog try undo {rid} to try again{over}"))
        return U.FAILED
    style = "bad" if status == U.AUTO_UNDONE else "change"
    lead = f"Why: {reason}." if status == U.AUTO_UNDONE else (reason[0].upper() + reason[1:] + "." if reason else "")
    console.print(_card(record, title, style, lead, lines,
                        next_step=(f"sniffdog sandbox {ns}/{changes[0].name}" if status == U.AUTO_UNDONE and changes
                                   and changes[0].kind != "created" else ""),
                        next_note=("a walled copy where you (or an agent) can re-apply the change and see why it failed, "
                                   "without touching production" if status == U.AUTO_UNDONE else "")))
    return status


def undo_all(record: dict, changes: list[U.Change], clients: U.Clients,
             force: bool = False, say: Callable[[str], None] = lambda words: None) -> tuple[bool, list[str]]:
    from . import addons

    why = addons.locked_text(record, [c.before for c in changes])
    if why:
        return False, [why]
    ns, timer = record["namespace"], _timer(record)
    ok, broken, lines = True, False, []
    for c in reversed(changes):
        done, line = U.undo_change(clients, ns, c, force=force)
        ok &= done
        broken |= not done and U.NOT_WRITTEN in line
        lines.append(line)
    # only now: both write only over what the command left, so they can't get in each other's way, and as long as something is not
    # back the timer in the cluster is still there for it
    if broken and _in_cluster(record):
        record["cluster_does_it"] = True
        does = "undoes it" if timer.get("armed") else "should undo it, though it has not shown there that it can,"
        return False, [*lines, f"the timer in the cluster is still there, and {does} at {_fires(record)}"]
    stopped = _end_timer(record, clients, say, patience=20.0)
    if record.get("also"):
        lines.append(f"not put back: {', '.join(record['also'])}" + ("" if record["also"][-1].endswith(")") else " (there is no undo for that)"))
    if record.get("helm_note"):
        lines.append(record["helm_note"])
    if stopped.begun == "running":
        lines.append("the cluster had begun to undo it too: it finds nothing left to do")
    elif not stopped.gone:
        lines.append(f"Its timer could not be removed from the cluster ({stopped.why}). It finds nothing to do now, but if the same change "
                     f"is made again before {_fires(record)} it undoes that too. To remove it: {_by_hand(record, stopped.left)}")
    elif stopped.left:
        lines.append(f"Its timer is switched off, but could not be removed ({stopped.why}): {_by_hand(record, stopped.left)}")
    else:
        timer.update(state=NONE, armed=False, cronjobs=[])
    return ok, lines


def _card(record: dict, title: str, style: str, lead: str, lines: list[str] | None = None,
          next_step: str = "", next_note: str = "") -> Panel:
    body: list = [Text(lead, style="bold")] if lead else []
    for line in lines or []:
        body.append(Text.assemble(("  · ", "muted"), line))
    if next_step:
        body += [Text(""), Text.assemble(("next: ", "muted"), (next_step, "accent"))]
        if next_note:
            body.append(Text("      " + next_note, style="muted"))
    colour = {"ok": _accent(), "bad": "red", "change": "yellow"}.get(style, _accent())
    return Panel(Group(*body) if body else Text(""), title=f"[{style}]{escape(title)}[/] {escape(record['id'])}",
                 title_align="left", border_style=colour, padding=(0, 2))


def _pick(change_id: Optional[str], *, armed_only: bool = True) -> dict:
    console = _console()
    if change_id:
        try:
            rec = U.load(change_id)
        except ValueError as e:
            console.print(f"[red]error:[/] {escape(str(e))}")
            raise typer.Exit(2) from None
        if rec is None:
            where = "here or on the team server" if _team_on() else "on this machine"
            console.print(f"[red]error:[/] no change {escape(change_id)} {where}. "
                          "[accent]sniffdog try[/] lists them.")
            raise typer.Exit(1)
        return rec
    armed = [r for r in U.all_records(100) if r.get("status") == U.ARMED] if armed_only else []
    from .cli import _can_prompt

    if len(armed) > 1 and _can_prompt():  # more than one on a timer: say which, rather than guess
        from .connect_cli import pick

        me = _me()
        mine_first = sorted(armed, key=lambda r: (r.get("by") not in (me, None), -(r.get("created") or 0)))
        chosen = pick("Which change?", [
            (r["id"], f"{r['id']}  {_outcome_words(r):<22} "
                      + "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or [])
                      + ("" if r.get("by") in (me, None) else f"   @{r['by']}")) for r in mine_first])
        if not chosen:
            raise typer.Exit(1)
        return next(r for r in armed if r["id"] == chosen)
    rec = U.latest_armed(by=_me()) if armed_only else next(iter(U.all_records(1)), None)
    if rec is None:
        others = [r for r in U.all_records(50) if r.get("status") == U.ARMED] if armed_only else []
        if others:
            names = ", ".join(f"{r['id']} (@{r.get('by') or '?'})" for r in others[:3])
            console.print(f"None of your changes is on an undo timer. Teammates' are: {escape(names)}. "
                          "Name one to act on it, e.g. [accent]sniffdog try keep " + escape(others[0]["id"]) + "[/].")
            raise typer.Exit(1)
        console.print("Nothing is on an undo timer right now. [accent]sniffdog try[/] lists recent ones.")
        raise typer.Exit(1)
    return rec


def _complete_change(incomplete: str) -> list[tuple[str, str]]:
    """Tab completion: changes still on an undo timer, with what each one changed."""
    try:
        records = [r for r in U.all_records(60) if r.get("status") == U.ARMED]
    except Exception:  # noqa: BLE001 - completion must never print an error
        return []
    return [(r["id"], "; ".join(f"{c['name']}: {', '.join(c.get('words') or [])}" for c in r.get("changes") or []))
            for r in records if r["id"].startswith(incomplete)]


def keep(change_id: Optional[str] = typer.Argument(None, help="the change id (left out: yours, or pick one)",
                                                    autocompletion=_complete_change)):
    """Keep a change that is on an undo timer. Needs a person at a terminal."""
    from .cli import _require_person

    _require_person("keeping a change")
    console = _console()
    rec = _pick(change_id)
    if rec.get("status") == U.EXPIRED and rec.get("reverted") is False:  # nothing undid it in time: it is there, and it may stay
        _finish(rec, U.KEPT, "kept by a person", NOW())
        console.print(f"  [ok]✓ kept[/] {escape(rec['id'])}: {escape(_refs(rec))} stays as it is.")
        return
    if rec.get("status") != U.ARMED:
        console.print(f"{escape(rec['id'])} is not on a timer any more: it was {escape(_outcome_words(rec))}.")
        raise typer.Exit(1)
    clients = _connect_to(rec)
    result = keep_change(rec, clients, say=lambda words: console.print(f"  [muted]{escape(words)}[/]"))
    _tell_kept(console, rec, result)
    if result[0] in (U.KEPT, "off"):
        _telemetry(U.KEPT, True, bool(rec.get("detached")))
        return
    raise typer.Exit(1)


def undo_cmd(change_id: Optional[str] = typer.Argument(None, help="the change id (left out: yours, or pick one)",
                                                    autocompletion=_complete_change),
             force: bool = typer.Option(False, "--force", help="undo even though it was changed again since")):
    """Undo a change now. Works from anywhere, scripts and agents included: putting things back is always allowed."""
    console = _console()
    rec = _pick(change_id)
    if rec.get("status") in (U.UNDONE, U.AUTO_UNDONE) or (rec.get("status") == U.EXPIRED and rec.get("reverted")):
        console.print(f"{escape(rec['id'])} is already undone ({escape(_outcome_words(rec))}).")
        return
    if rec.get("status") == U.NO_CHANGE:
        console.print(f"{escape(rec['id'])} changed nothing, so there is nothing to undo.")
        return
    clients = _connect_to(rec, force=force is True)
    changes = [U.Change.from_dict(c) for c in rec.get("changes") or []]
    if (moved := _read(console, lambda: changed_since(rec, changes, clients), rec.get("context") or "")) and not force:
        console.print(f"[change]careful:[/] {escape(', '.join(moved))} changed again after {escape(rec['id'])}. "
                      "Undoing would also throw those later changes away. Add --force if that is what you want.")
        raise typer.Exit(1)
    ok, lines = undo_all(rec, changes, clients, force=force is True, say=lambda words: console.print(f"  [muted]{escape(words)}[/]"))
    if rec.pop("cluster_does_it", False):
        U.save(rec)
        console.print(_card(rec, "not undone from here", "bad", "The cluster does it by itself:", lines))
        raise typer.Exit(1)
    _finish(rec, U.UNDONE if ok else U.FAILED, "undone with sniffdog try undo" if ok else "; ".join(lines), NOW())
    _telemetry(U.UNDONE if ok else U.FAILED, bool((rec.get("cluster_timer") or {}).get("armed")),
               bool(rec.get("detached")))
    console.print(_card(rec, "undone" if ok else "undo failed", "change" if ok else "bad", "", lines))
    if not ok:
        raise typer.Exit(1)


def changed_since(rec: dict, changes: list[U.Change], clients: U.Clients) -> list[str]:
    """What was changed again after this change was made: an undo would throw that away too."""
    moved = []
    for c in changes:
        cur = _current(rec, c, clients)
        # what somebody changed elsewhere on a Deployment stays anyway: only the same parts count
        edited = U.changed_since(cur, c) if c.resource == "deployment" and cur is not None else U.edited_since(cur, c)
        if (U.made_again(cur, c) or edited) and not U.is_reverted(cur, c):
            moved.append(c.ref)
    return moved


def _outcome_words(rec: dict) -> str:
    st = rec.get("status")
    if st == U.ARMED:
        left, doing = rec["deadline"] - NOW(), rec.get("doing")
        if _state(rec) == OFF:
            return "stays, timer switched off"
        if doing == "unguarded":
            return "still changed, and no timer any more"
        if left > 0:
            return f"armed, {U.clock_left(left)} left"
        return {"undoing": "time is up, being undone right now",
                "waiting": "time is up, the cluster has not begun yet"}.get(doing or "", "time is up")
    if st == U.EXPIRED:
        return "reverted at the deadline" if rec.get("reverted", True) else "not undone"
    return {U.KEPT: "kept", U.UNDONE: "undone", U.AUTO_UNDONE: "undone automatically", U.FAILED: "failed",
            U.NO_CHANGE: "nothing changed"}.get(st, st or "?")


def reconcile(rec: dict, clients_for: Callable[[dict], U.Clients | None]) -> dict:
    """Learn from the cluster how an armed change stands, and close it when it is over. Nothing is deleted under an undo that is
    running, and nothing is said that was not looked at. ``rec["doing"]`` tells what goes on while it is still open."""
    if rec.get("status") != U.ARMED:
        return rec
    timer, state, late = _timer(rec), _state(rec), NOW() - rec["deadline"]
    if late < 0 and (state == U.PROVEN or state in (NONE, U.UNPROVEN) and not (not _in_cluster(rec) and _terminal_gone(rec))):
        return rec
    if late < 0 and state in (NONE, U.UNPROVEN):
        return {**rec, "doing": "unguarded"}
    clients = clients_for(rec)
    if clients is None:
        return rec
    ns, rid, names = rec["namespace"], rec["id"], timer.get("cronjobs")
    if state == OFF:  # kept, and its timer could only be switched off: perhaps it can be removed now
        stopped = U.stop_timer(clients, ns, rid, names)
        return _finish(rec, U.KEPT, "kept by a person", NOW()) if stopped.gone and not stopped.left else rec
    if state == ARMING and _terminal_gone(rec):
        _finish_arming(rec, clients)
        names = timer.get("cronjobs")
    if late < 0:
        if state == U.CHECKING:
            _look(rec, clients)
        return {**rec, "doing": "unguarded"} if not _in_cluster(rec) and _terminal_gone(rec) else rec

    if ended_elsewhere(rec, clients):
        return rec
    there = _in_cluster(rec)
    fired = U.timer_fired(clients, ns, rid) if there else None
    if fired == "running":
        return {**rec, "doing": "undoing"}
    try:
        crons = U.live_crons(clients, ns, rid, names) if there else {}
        if crons and not all(crons.values()) and (late < 90 or not fired and late < U.CATCH_UP):
            return {**rec, "doing": "waiting"}
        now = [(c, _current(rec, c, clients)) for c in (U.Change.from_dict(c) for c in rec.get("changes") or [])]
        left = [(c, current) for c, current in now if not U.is_reverted(current, c)]
        if left and late < 90 and fired != "done":
            return rec  # just due: whoever undoes it may still be at work
    except Exception:  # noqa: BLE001 - cannot tell now; try again next time
        return rec
    if there or timer.get("objects"):
        U.stop_timer(clients, ns, rid, names)
    reverted = not left
    if reverted:
        why = "reverted by the cluster timer" if fired else "back as it was at the deadline"
    elif fired == "failed":
        again = [c.ref for c, current in left if U.made_again(current, c)]
        edited, partly = [], []
        for c, current in left:
            if c.ref not in again and U.edited_since(current, c):
                still, others = U.not_back(current, c)
                edited.append(f"{c.ref} ({U._listed(still)})" if others else c.ref)
                partly += [c.ref] if others else []
        what = [f"{', '.join(refs)} was {how} after your command" for refs, how in ((again, "made again"),
                                                                                  (edited, "edited")) if refs]
        why = (f"the cluster timer held back: {' and '.join(what)}, so {'that' if partly else 'it'} was left as it is"
               + (", and the rest went back" if partly else "") if what else "the cluster timer ran but could not revert it")
    elif fired == "done":
        why = "the cluster timer put it back, and it was changed again since"
    elif crons and all(crons.values()):
        why = "its timer in the cluster had been switched off"
    elif crons:
        why = "the cluster never began the undo (its controller manager starts it)"
    elif there:
        why = "its timer is gone from the cluster: somebody removed it, or made the change again after it was undone"
    else:
        why = "nobody kept or undid it, and nothing was watching when time ran out"
    rec.update(reverted=reverted)
    return _finish(rec, U.EXPIRED, why, NOW())


def _finish_arming(rec: dict, clients: U.Clients) -> None:
    """Its terminal died while it was being armed. When all of the timer is there it may do its work, and is called untried; half a
    timer is taken away, because a change must not go back in pieces."""
    timer = _timer(rec)
    if timer.get("cronjobs") and _still_there(rec, clients):
        if U.rehearsal(clients, rec["namespace"], rec["id"], 0.0)[1] == U.NO_REHEARSAL:
            timer.update(untried=True)
        else:
            timer.update(state=U.CHECKING, sent=rec["armed_at"])
    else:
        U.stop_timer(clients, rec["namespace"], rec["id"], timer.get("cronjobs"))
        U.disarm(clients, rec["namespace"], rec["id"])
        timer.update(state=NONE, cronjobs=[], why_not="its terminal was closed while the timer was being made")
    U.update(rec["id"], cluster_timer=timer)


def _notes(rec: dict) -> str:
    """What a person has to know about a change that is still open, beyond the time it has left; "" when there is nothing."""
    timer, rid = _timer(rec), rec["id"]
    yours = f"undo it with [accent]sniffdog try undo {rid}[/], or keep it with [accent]sniffdog try keep {rid}[/]"
    if _state(rec) == OFF:
        return (f"{rid} stays as it is, but its timer, switched off, is still in the cluster: it could not be removed "
                f"({escape(timer.get('why_not') or '')}). Somebody who may: {escape(_by_hand(rec))}")
    if rec.get("doing") == "unguarded":
        why = timer.get("why_not") or ""
        closed = why if why.startswith("its terminal was closed") else "its terminal is closed" + (f" ({why})" if why else "")
        return f"{rid} is still changed, and nothing undoes it any more: {escape(closed)}. {yours[0].upper()}{yours[1:]}."
    if timer.get("stuck") and NOW() < rec["deadline"]:
        return (f"{rid} could not be kept: its timer could not be removed ({escape(timer['stuck'])}) and puts it back at {_fires(rec)}. "
                f"Somebody who may: {escape(_by_hand(rec))}")
    if timer.get("untried"):
        return (f"{rid}: its terminal was closed before the timer in the cluster had been tried out. It should undo it at {_fires(rec)}. To "
                f"be sure, {yours}.")
    return ""


def changes_cmd(as_json: bool = typer.Option(False, "--json"),
                limit: int = typer.Option(20, "--limit", help="how many to show")):
    """Recent changes made with `sniffdog try`, and what became of each."""
    console = _console()
    cache: dict[str, U.Clients | None] = {}

    def clients_for(rec: dict) -> U.Clients | None:
        key = rec.get("context") or ""
        if key not in cache:
            try:
                cache[key] = CLIENTS(key or None)
            except Exception:  # noqa: BLE001 - no cluster now: show what is known
                cache[key] = None
        return cache[key] if cache[key] is not None and _is_its_cluster(rec, cache[key]) else None

    records = [reconcile(r, clients_for) for r in U.all_records(limit)]
    if as_json:
        slim = [{k: v for k, v in r.items() if k not in ("changes",)}
                | {"changed": [{"name": c["name"], "kind": c["kind"], "words": c["words"]} for c in r.get("changes") or []]}
                for r in records]
        typer.echo(json.dumps(slim, indent=2, default=str))
        return
    if not records:
        console.print("No changes yet. Try one: [accent]sniffdog try -- kubectl -n <ns> set env deploy/<name> "
                      "KEY=value[/]")
        return
    t = Table(box=None, header_style="muted", pad_edge=False, padding=(0, 2))
    me = _me()
    team = any((r.get("by") or me) != me for r in records)  # a "who" column only when someone else is in it
    for col in ("id", "when", *(("who",) if team else ()), "what changed", "outcome", "command"):
        t.add_column(col, no_wrap=col != "what changed" and col != "command", overflow="fold")
    for r in records:
        what = "; ".join(f"{c['name']}: {', '.join(c['words'])}" for c in r.get("changes") or []) or "-"
        st = r.get("status")
        if r.get("also") and st != U.KEPT:
            what += "; no undo for " + U._listed([re.split(r" \(|, deleted with ", a)[0] for a in r["also"]], 3)
        style = {U.ARMED: "accent", U.KEPT: "ok", U.AUTO_UNDONE: "bad", U.FAILED: "bad"}.get(st, "")
        if st == U.EXPIRED and r.get("reverted") is False:
            style = "bad"
        when = time.strftime("%b %d %H:%M", time.localtime(r.get("created") or 0))
        cmd = r.get("command") or ""
        who = (("you" if (r.get("by") or me) == me else "@" + r["by"]),) if team else ()
        outcome = _outcome_words(r)
        if st not in (U.ARMED, None) and r.get("updated_by") and r["updated_by"] != me and st != U.EXPIRED:
            outcome += f" by @{r['updated_by']}"
        t.add_row(r["id"], when, *who, escape(what), Text(outcome, style=style),
                  Text(cmd if len(cmd) <= 60 else cmd[:59] + "…", style="muted"))
    console.print(t)
    for note in filter(None, (_notes(r) for r in records if r.get("status") == U.ARMED)):
        console.print(f"  [bad]▲[/] {note}")
    stranded = [r for r in records if r.get("status") == U.EXPIRED and r.get("reverted") is False]
    for r in stranded:
        console.print(f"  [bad]{escape(r['id'])} is still changed[/]: {escape(r.get('reason') or '')}. "
                      f"Undo it with [accent]sniffdog try undo {r['id']}[/], or keep it with "
                      f"[accent]sniffdog try keep {r['id']}[/].")
    armed = [r for r in records if r.get("status") == U.ARMED and _state(r) != OFF and r.get("doing") != "unguarded" and NOW() < r["deadline"]]
    if armed:
        console.print(f"  [muted]{len(armed)} on a timer: sniffdog try keep <id> keeps one, sniffdog try undo <id> undoes it.[/]")


def register(app: typer.Typer) -> None:
    panel = "Changes"
    app.command("try", rich_help_panel=panel, context_settings={"ignore_unknown_options": True,
                                                                "allow_interspersed_args": False})(try_cmd)
