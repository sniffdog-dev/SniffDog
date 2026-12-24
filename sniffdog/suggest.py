"""Finishing what a person types: the names and ids they would otherwise look up, and the next thing to say.

Three places use it: the chat and the first screen (a menu while typing, and grey words that Tab or the right arrow takes), the
home screen's question box, and Tab in the shell. Everything comes from this machine: the services Sniffdog saw at its last look
at this cluster, the fixes and notes kept here, and what was asked before. No model is called, and nothing is read from the
cluster while someone types; only Tab after `sniffdog try -- kubectl …` asks kubectl, which finishes its own commands.

What is offered is never sent by itself: Enter on an empty line sends nothing. And the question that approves a change does not
come here at all (``cli.typed_answer``): there, only what a person typed counts.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

import typer

from . import guard_context as C
from . import names as names_of
from . import settings

KEEP_WORKLOADS, KEEP_CLUSTERS = 3000, 12
WORD = 3  # letters of a name before it is offered in the middle of a sentence: "ch" is most often another word
_LAST = re.compile(r"[a-z0-9][a-z0-9._/-]*$")
_WAITING, _SHIPPABLE = ("awaiting_approval",), ("confirmed",)


# ── the names seen at the last look ──────────────────────────────────────────

def _names_file() -> Path:
    return Path(C.home()) / "names.json"


_read: tuple = (None, {})  # (which file, as it was, its names): a key press does not read it again


def _all_names() -> dict:
    global _read
    path = _names_file()
    try:
        at = path.stat()
        state = (str(path), at.st_mtime_ns, at.st_size)
        if _read[0] != state:
            kept = json.loads(path.read_text(encoding="utf-8"))
            _read = (state, kept if isinstance(kept, dict) else {})
        return _read[1]
    except (OSError, ValueError):
        return {}


def names(context: str) -> dict:
    """{"at", "workloads": [[namespace, name]], "broken": ["namespace/name"]} of one cluster; empty when it was never read."""
    found = _all_names().get(context or "")
    return found if isinstance(found, dict) else {"at": 0, "workloads": [], "broken": []}


def keep_names(context: str, workloads: list[tuple[str, str]], broken: list[str], whole: bool) -> None:
    """Remember what a look at the cluster showed. ``whole``: it saw every namespace; otherwise only those it names are new."""
    kept, now = dict(_all_names()), time.time()
    fresh = {(str(ns), str(name)) for ns, name in workloads}
    if not whole:
        looked = {ns for ns, _ in fresh} | {ref.split("/")[0] for ref in broken}
        old = names(context)
        fresh |= {(ns, name) for ns, name in old["workloads"] if ns not in looked}
        broken = [*broken, *(ref for ref in old["broken"] if ref.split("/")[0] not in looked)]
    kept[context or ""] = {"at": now, "workloads": [list(w) for w in sorted(fresh)[:KEEP_WORKLOADS]], "broken": broken[:20]}
    kept = dict(sorted(kept.items(), key=lambda kv: -(kv[1].get("at") or 0))[:KEEP_CLUSTERS])
    path = _names_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{os.getpid()}")
        part.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(part, path)
    except OSError:
        pass  # a read-only home: nothing is offered next time, nothing else is lost


# ── how well a word fits a name ──────────────────────────────────────────────

def best(word: str, choices: list[tuple], limit: int = 20) -> list[tuple]:
    """The choices whose first item fits: those that start with the word, then those with a later part that does. Only when there
    are none, those it was probably meant to be: a letter missing, doubled, wrong or swapped with its neighbour."""
    others = [c for c in choices if c[0] != word]
    found = [c for c in others if c[0].startswith(word)]
    if len(word) > WORD and len(found) < limit:
        later = re.compile(rf"[-_./]{re.escape(word)}")
        found += [c for c in others if word in c[0] and not c[0].startswith(word) and later.search(c[0])]
    if found or len(word) < 5:
        return found[:limit]
    from rapidfuzz import process
    from rapidfuzz.distance import OSA

    near: dict[int, int] = {}
    for n in (len(word) - 1, len(word), len(word) + 1):  # the word is the start of a name, so it is held against starts
        for _, off, i in process.extract(word, [c[0][:n] for c in others], scorer=OSA.distance, limit=limit,
                                         score_cutoff=1 if len(word) < 9 else 2):
            near[i] = min(off, near.get(i, off))
    return [others[i] for i in sorted(near, key=lambda i: (near[i], i))][:limit]


# ── the fixes and notes kept here ────────────────────────────────────────────

def _fixes(limit: int = 60) -> list[dict]:
    """The last fixes on this machine: {"id", "sub", "status", "promotion", "what"}."""
    path = C._memory_path()
    subs = {s["contract_id"]: s for s in C._rows(path, "SELECT id, contract_id, status, promotion FROM referee_submissions")}
    out = []
    for row in C._rows(path, "SELECT id, contract, status, outcome FROM attempts ORDER BY proposed_at DESC LIMIT ?", (limit,)):
        if str(row["id"]).endswith("-p"):
            continue
        contract, sub = C._json(row["contract"], {}), subs.get(row["id"]) or {}
        where = next((names_of.where(a.get("namespace"), a.get("target")) for a in contract.get("actions") or [] if a.get("target")), "")
        status = sub.get("status") or row["outcome"] or row["status"]
        words = {"awaiting_approval": "waiting for approval", "applied": "shipped"}.get(
            sub.get("promotion") or status, C.outcome_words(status, contract))
        out.append({"id": row["id"], "sub": sub.get("id"), "status": status, "promotion": sub.get("promotion"),
                    "what": f"{words} · {C.change_words(contract)} on {where}"})
    return out


def _notes(context: str) -> list[tuple[str, str]]:
    return [(r["id"], r["text"]) for r in C._rows(
        os.path.join(C.home(), "notes.sqlite3"),
        "SELECT id, text FROM notes WHERE scope IN (?, '') ORDER BY created_at DESC LIMIT 200", (context,))]


# ── the chat's input box ─────────────────────────────────────────────────────

class Box:
    """What the input box of one conversation offers."""

    def __init__(self, context: str = "", commands: bool = True) -> None:
        self.context, self.commands = context, commands
        self._next: list[str] = []  # what follows from the last answer
        self._past: list[str] | None = None
        self._last: tuple = (None, [])  # the last line looked at, and what fits it
        self.completer, self.auto_suggest = _parts(self)

    # what happened

    def happened(self, tool: str, text: str) -> None:
        """A tool answered: what a person would most likely say next. Never "ship it" first without a proof."""
        def said(key: str) -> str:
            m = re.search(rf'"{key}":\s*"([^"]*)"', text)
            return m.group(1) if m else ""

        words, promotion, dep = said("words"), said("promotion"), said("deployment")
        if tool == "propose_change":
            self._next = ["test it on a copy" if said("verification") != "part" else "test it on some of its pods",
                          "what could go wrong with it?"] if said("status") == "awaiting_approval" else [
                "what else could fix it?"]
        elif tool == "test_change":
            self._next = {"proven": ["ship it", "show me the proof"],
                          "weak proof": ["what could still make it fail?", "what else could fix it?", "ship it"],
                          "couldn't tell": ["how could we measure it?", "what else could fix it?"]}.get(
                words, [f"is {dep or 'it'} healthy now?"] if words in ("resolved", "improved") else ["what else could fix it?"])
        elif tool == "ship_change":
            self._next = ["why was it put back?", "what else could fix it?"] if promotion in ("rolled_back", "failed") else [
                f"is {dep or 'it'} healthy now?"] if promotion == "applied" else ["what else could fix it?"]
        elif tool == "plan_fixes" and '"contract_id"' in text:
            self._next = ["test the first one on a copy", "why that one?"]

    def asked(self, text: str) -> None:
        """A person said something: what was offered before belongs to the past."""
        self._next = []
        past = self._history()
        if text in past:
            past.remove(text)
        past.insert(0, text)

    # what is offered

    def steps(self) -> list[str]:
        """What to say next, the likeliest first."""
        if not settings.on("next"):
            return []
        if self._next:
            return self._next
        broken = [f"why is {ref.split('/')[-1]} failing, and what would fix it?" for ref in names(self.context)["broken"][:3]]
        return broken + ["what changed in the last 24 hours?"] + ([] if broken else ["is anything about to break?"])

    def finish(self, text: str) -> str:
        """The grey words after what is typed: a next step, something asked before, or the rest of a service's name."""
        if len(text) < 2 or "\n" in text or not settings.on("grey"):
            return ""
        low = text.lower()
        for line in [*self.steps(), *self._history()]:
            if line.lower().startswith(low) and len(line) > len(text) and "\n" not in line:
                return line[len(text):]
        fit = [(name, at) for name, _, at in self.words(text) if at < 0]
        if len(fit) != 1 or not text.endswith(fit[0][0][:-fit[0][1]]):  # several, or a typo: the menu says which
            return ""
        return fit[0][0][-fit[0][1]:]

    def words(self, text: str) -> list[tuple[str, str, int]]:
        """(what can stand here, what it is, where it starts counted back from the cursor). The menu and the grey words ask for
        the same line at the same key press: it is worked out once."""
        if text.startswith("/"):  # ids and notes change while the chat is open
            return self._words(text)
        names(self.context)
        state = (text, _read[0])  # the names file as it is now
        if self._last[0] != state:
            self._last = (state, self._words(text))
        return self._last[1]

    def _words(self, text: str) -> list[tuple[str, str, int]]:
        from . import thinking

        if self.commands and text.startswith("/"):
            from .ui import SLASH_COMMANDS

            cmd, space, arg = text.partition(" ")
            if not space:
                return [(c, what.split(": ", 1)[-1] if what.startswith("/") else what, -len(text))
                        for c, what in best(text.lower(), list(SLASH_COMMANDS.items()))]
            if cmd == "/settings" and " " in arg:
                key, last = arg.split(" ", 1)
                return [(c, "", -len(last)) for c in next((s.choices for s in settings.ALL if s.key == key), ())
                        if c.startswith(last) and c != last]
            choices = {"/settings": lambda: [(s.key, f"{settings.value(s.key)} · {s.name}") for s in settings.ALL],
                       "/fix": lambda: [(f["id"], f["what"]) for f in _fixes()],
                       "/verdict": lambda: [(f["sub"], f["what"]) for f in _fixes() if f["sub"]],
                       "/forget": lambda: _notes(self.context),
                       "/thinking": lambda: [(m, thinking.MODE_HELP.get(m, "")) for m in thinking.MODES] + [
                           (e, "effort") for e in thinking.EFFORTS if e not in thinking.MODES]}.get(cmd, list)()
            last = arg.split(" ")[-1]
            return [(c, what, -len(last)) for c, what in choices if c.startswith(last) and c != last]
        m = _LAST.search(text)
        word = m.group(0) if m else ""
        if len(word) < WORD:
            return []
        if word.startswith(("sub_", "fc_")):
            return [(i, f["what"], -len(word)) for f in _fixes() for i in (f["sub"], f["id"])
                    if i and i.startswith(word) and i != word][:20]
        seen = names(self.context)
        services = sorted(((ns, name, f"in {ns}" + (" · failing now" if f"{ns}/{name}" in seen["broken"] else ""))
                           for ns, name in seen["workloads"]), key=lambda s: "failing" not in s[2])
        if word.startswith(("deploy/", "deployment/")):
            word = word.split("/", 1)[1]
            return [(name, what, -len(word)) for name, what in best(word, [(n, w) for _, n, w in services])] if word else []
        if "/" in word:
            return [(ref, what, -len(word)) for ref, what in best(word, [(f"{ns}/{n}", w) for ns, n, w in services])]
        return [(name, what, -len(word)) for name, what in best(
            word, [(n, w) for _, n, w in services] + [(ns, "namespace") for ns in sorted({ns for ns, _, _ in services})])]

    def _history(self) -> list[str]:
        if self._past is None:
            from prompt_toolkit.history import FileHistory

            path = Path(C.home()) / "chat-history"
            try:
                self._past = list(dict.fromkeys(FileHistory(str(path)).load_history_strings()))[:500] if path.is_file() else []
            except OSError:
                self._past = []
        return self._past

    # the box itself

    def session(self, **kw):
        """The input line: a menu while typing, grey words, Tab and the right arrow to take them."""
        from prompt_toolkit import PromptSession
        from prompt_toolkit.styles import Style

        style = Style.from_dict({
            "placeholder": "#64748b", "auto-suggestion": "#64748b", "hint": "#475569", "frame.border": "#475569",
            "completion-menu": "bg:#0f172a", "completion-menu.completion": "bg:#0f172a #cbd5e1",
            "completion-menu.completion.current": "bg:#10b981 #03130c bold noreverse",
            "completion-menu.meta.completion": "bg:#0f172a #64748b", "completion-menu.meta.completion.current": "bg:#134e3a #d1fae5",
            "scrollbar.background": "bg:#1e293b", "scrollbar.button": "bg:#475569"})
        return PromptSession(**{"placeholder": self._placeholder, "style": style, "completer": self.completer,
                                "auto_suggest": self.auto_suggest, "complete_while_typing": True, "key_bindings": self._keys(),
                                "reserve_space_for_menu": 6, **kw})

    def _placeholder(self):
        steps = self.steps()
        return [("class:placeholder", steps[0]), ("class:hint", "   tab")] if steps else ""

    def _keys(self):
        from prompt_toolkit.filters import completion_is_selected
        from prompt_toolkit.key_binding import KeyBindings

        keys = KeyBindings()

        def put(buffer, text: str) -> None:
            buffer.text = text
            buffer.cursor_position = len(text)
            buffer.cancel_completion()

        @keys.add("tab")
        def take(event) -> None:
            b, steps = event.current_buffer, self.steps()
            if b.complete_state:
                b.complete_next()
            elif not b.text and steps:
                put(b, steps[0])
            elif b.text in steps and len(steps) > 1:
                put(b, steps[(steps.index(b.text) + 1) % len(steps)])
            elif b.suggestion and b.suggestion.text and b.document.is_cursor_at_the_end:
                b.insert_text(b.suggestion.text)
            else:
                b.start_completion(select_first=False)

        @keys.add("right")
        def right(event) -> None:
            b, steps = event.current_buffer, self.steps()
            if not b.text and steps:
                put(b, steps[0])
            elif b.suggestion and b.suggestion.text and b.document.is_cursor_at_the_end:
                b.insert_text(b.suggestion.text)
            else:
                b.cursor_right()

        @keys.add("enter", filter=completion_is_selected)
        def chosen(event) -> None:
            """Enter on a menu entry takes it; a command that needs nothing more runs at once."""
            b = event.current_buffer
            b.complete_state = None
            if b.text.startswith("/") and " " not in b.text and b.text not in ("/fix", "/verdict", "/forget", "/remember"):
                b.validate_and_handle()

        return keys


def _parts(box: Box):
    """The two objects prompt_toolkit asks: for the menu, and for the grey words."""
    from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
    from prompt_toolkit.completion import Completer, Completion

    class Menu(Completer):
        def get_completions(self, document, complete_event):
            if not complete_event.completion_requested and not settings.on("list"):
                return
            for text, what, at in C.known(box.words, document.text_before_cursor):
                yield Completion(text, start_position=at, display_meta=what)

    class Grey(AutoSuggest):
        def get_suggestion(self, buffer, document):
            rest = "".join(C.known(box.finish, document.text)) if document.is_cursor_at_the_end else ""
            return Suggestion(rest) if rest else None

    return Menu(), Grey()


def meant(command: str, commands) -> str:
    """The command a mistyped one was meant to be, or ""."""
    from rapidfuzz import process
    from rapidfuzz.distance import OSA

    found = process.extractOne(command, list(commands), scorer=OSA.normalized_similarity, score_cutoff=0.6)
    return found[0] if found else ""


# ── Tab in the shell ─────────────────────────────────────────────────────────
# Each press starts a new process, so these read this machine's files only and say nothing when there is nothing.

def _context() -> str:
    from . import connect

    C.known(lambda: connect.apply_saved() or [])  # the cluster `sniffdog connect` chose
    return os.getenv("SNIFFDOG_KUBE_CONTEXT") or C.current_context()


def shell_fixes(incomplete: str) -> list[tuple[str, str]]:
    return [(f["id"], f["what"]) for f in C.known(_fixes) if f["id"].startswith(incomplete)]


def _submissions(incomplete: str, wanted) -> list[tuple[str, str]]:
    return [(f["sub"], f["what"]) for f in C.known(_fixes) if f["sub"] and f["sub"].startswith(incomplete) and wanted(f)]


def shell_submissions(incomplete: str) -> list[tuple[str, str]]:
    return _submissions(incomplete, lambda f: True)


def shell_waiting(incomplete: str) -> list[tuple[str, str]]:
    return _submissions(incomplete, lambda f: f["status"] in _WAITING)


def shell_shippable(incomplete: str) -> list[tuple[str, str]]:
    return _submissions(incomplete, lambda f: f["status"] in _SHIPPABLE and not f["promotion"])


def shell_open(incomplete: str) -> list[tuple[str, str]]:
    """Those a person can still say no to."""
    return _submissions(incomplete, lambda f: f["status"] in _WAITING + _SHIPPABLE and not f["promotion"])


def shell_notes(incomplete: str) -> list[tuple[str, str]]:
    return [(i, text) for i, text in C.known(_notes, C.known(lambda: [_context()])[0]) if i.startswith(incomplete)]


def shell_workloads(incomplete: str) -> list[tuple[str, str]]:
    """`shop/checkout`, found by either half."""
    seen = names(_context())
    return [(f"{ns}/{name}", "failing now" if f"{ns}/{name}" in seen["broken"] else "") for ns, name in seen["workloads"]
            if f"{ns}/{name}".startswith(incomplete) or name.startswith(incomplete)]


def shell_namespaces(incomplete: str) -> list[str]:
    return [ns for ns in sorted({ns for ns, _ in names(_context())["workloads"]}) if ns.startswith(incomplete)]


def shell_settings(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    key = ctx.params.get("key")
    if key:
        return [(c, "") for s in settings.ALL if s.key == key for c in s.choices if c.startswith(incomplete)]
    return [(s.key, s.name) for s in settings.ALL if s.key.startswith(incomplete)]


def shell_commands(incomplete: str) -> list[str]:
    from .cli import app

    root = typer.main.get_command(app)
    return [n for n, c in sorted(root.commands.items()) if n.startswith(incomplete) and not getattr(c, "hidden", False)]


KUBECTL_SECONDS = 3


def kubectl_words(before: list[str], incomplete: str) -> list[tuple[str, str]]:
    """What can come next in a kubectl command, asked of kubectl itself (the way its own shell completion does it). It reads the
    cluster `sniffdog try` would change; it changes nothing, and nothing but kubectl is ever started."""
    if not before:
        return [("kubectl", "the change to try")] if "kubectl".startswith(incomplete) else []
    from backend.harness import kube, programs

    program = programs.find("kubectl") if before[0] == "kubectl" else None
    if not program:
        return []
    try:
        with kube.env_on(_context()) as env:
            out = programs.run([program, "__complete", *before[1:], incomplete], KUBECTL_SECONDS, env).stdout
    except Exception:  # noqa: BLE001 - too slow, or not there: Tab does nothing
        return []
    lines = [ln.partition("\t") for ln in out.splitlines() if ln and not re.fullmatch(r":\d+", ln)]
    return [(word, what) for word, _, what in lines]


def shell_try(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    """`sniffdog try`: keep or undo and the change, or the kubectl command to run."""
    before = list(ctx.params.get("command") or [])
    if before[:1] in (["keep"], ["undo"]):
        from .try_cli import _complete_change

        return _complete_change(incomplete) if len(before) == 1 else []
    own = [(w, what) for w, what in (("keep", "keep a change that is on a timer"), ("undo", "put a change back now"))
           if not before and w.startswith(incomplete)]
    return own + kubectl_words(before, incomplete)
