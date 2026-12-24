"""What a shell command line really runs.

An agent rarely sends one plain command. It sends several lines, loops, pipes, subshells, a here-document with a manifest in
it, a commit message that mentions ``kubectl apply`` in backticks. ``commands`` reads such a text the way the shell does and
returns the simple commands it runs, each as its words without the quotes: what is only text (quoted strings, comments, the
body of a here-document) is not a command, and what runs inside something else (``$(...)``, a loop, a subshell, a script fed
to ``bash``) is.

It reads bash and zsh, and PowerShell. It does not run anything, look anything up or fail: what it cannot make sense of it
returns as well as it can. A variable is filled in only when the same text set it to plain text before. Standard library only:
the guard uses it before every command that mentions a cluster tool.
"""

from __future__ import annotations

import re

MAX_DEPTH = 12  # substitutions inside substitutions; past this the text is left alone
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
PLAIN = re.compile(r"[^\s'\"\\$`;&|()<>#]+")
PLAIN_PS = re.compile(r"[^\s'\"$`;&|(){}#@,=<>]+")
QUOTED = re.compile(r"[^\"\\$`]+")
QUOTED_PS = re.compile(r"[^\"$`]+")
RESERVED = {"{", "}", "do", "done", "then", "else", "elif", "fi", "if", "while", "until", "!", "esac", "coproc"}
RESERVED_PS = {"if", "elseif", "else", "foreach", "for", "while", "do", "until", "try", "catch", "finally", "switch", "return",
               "in", "process", "begin", "end", "."}
NOT_RUN = {"for", "select", "case"}  # what follows is a list of words, not a command
SETTERS = {"export", "local", "declare", "readonly", "typeset"}
GO_TO = {"cd", "pushd", "set-location", "sl", "chdir", "push-location"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash", "fish"}
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "v": "\v"}


class Run:
    """One simple command: its words, what the same text had set before it (the kubeconfig, the folder), and the text it is
    given to read, when that stands right there (a here-document, or ``echo`` before the pipe)."""

    __slots__ = ("words", "kubeconfig", "folder", "given")

    def __init__(self, words: list[str], kubeconfig: str = "", folder: str = "", given: str = "") -> None:
        self.words, self.kubeconfig, self.folder, self.given = words, kubeconfig, folder, given


def commands(text: str, powershell: bool = False) -> list[Run]:
    """The simple commands a text runs, in the order in which they start."""
    reader = _PowerShell(text or "") if powershell else _Posix(text or "")
    try:
        reader.read(0, "")
    except (IndexError, RecursionError):  # cut off in the middle: what was read so far stands
        reader.end_command()
    return reader.runs


def program(word: str) -> str:
    """The name of a program without its folder and ending: ``C:\\tools\\kubectl.exe`` → ``kubectl``."""
    name = re.split(r"[\\/]", word)[-1].lower()
    for ending in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(ending):
            return name[: -len(ending)]
    return name


def quoted(words: list[str]) -> str:
    """Words as one command line again, readable and safe to paste."""
    return " ".join(w if w and not re.search(r"[\s'\"\\;&|()<>`*?#]", w) else "'" + w.replace("'", "'\\''") + "'" for w in words)


class _Reader:
    """What both shells share: collecting words into commands, and remembering what was set on the way."""

    def __init__(self, text: str, depth: int = 0, known: dict | None = None, runs: list | None = None) -> None:
        self.text, self.depth = text, depth
        self.known: dict[str, str] = {} if known is None else known
        self.runs: list[Run] = [] if runs is None else runs
        self.words: list[str] = []
        self.word: list[str] | None = None
        self.before: Run | None = None  # the command to the left of the pipe

    def add(self, piece: str) -> None:
        if self.word is None:
            self.word = []
        self.word.append(piece)

    def end_word(self) -> None:
        if self.word is not None:
            self.words.append("".join(self.word))
            self.word = None

    def spread(self, value: str) -> None:
        """An unquoted variable: its value falls apart into words."""
        parts = value.split()
        for i, part in enumerate(parts):
            if i:
                self.end_word()
            self.add(part)

    def end_command(self, pipe: bool = False) -> None:
        self.end_word()
        words, self.words = self.words, []
        words = self.trimmed(words)
        run = None
        if words:
            self.remember(words)
            left = self.before
            said = "" if left is None else left.given or (
                "\n".join(w for w in left.words[1:] if not re.fullmatch(r"-[neE]+", w))
                if left.words[0].lower() in ("echo", "printf", "write-output") or len(left.words) == 1 and " " in left.words[0]
                else "")
            run = Run(words, self.known.get("KUBECONFIG", ""), self.known.get("/folder", ""), said)
            self.runs.append(run)
        self.before = run if pipe else None

    def trimmed(self, words: list[str]) -> list[str]:
        raise NotImplementedError

    def remember(self, words: list[str]) -> None:
        head = words[0].lower()
        if head in GO_TO and len(words) > 1:
            goal = next((w for w in words[1:] if not w.startswith("-") or w == "-"), "")
            before = self.known.get("/folder", "")
            self.known["/folder"] = goal if re.match(r"[/\\~$-]|[A-Za-z]:", goal) or not before else f"{before}/{goal}"


class _Posix(_Reader):
    def trimmed(self, words: list[str]) -> list[str]:
        while words and words[0] in RESERVED:
            words = words[1:]
        if words and words[0] in NOT_RUN:
            return []
        if words and words[0] == "function":
            words = [w for w in words[2:] if w != "{"]
        return words

    def remember(self, words: list[str]) -> None:
        sets = words[1:] if words[0] in SETTERS else words
        if all(ASSIGNMENT.match(w) or (words[0] in SETTERS and w.startswith("-")) for w in sets):
            for w in sets:
                name, _, value = w.partition("=")
                if not name.startswith("-"):
                    self.known[name.rstrip("+")] = value
        super().remember(words)

    def read(self, i: int, until: str) -> int:
        """Read from ``i`` up to the closing ``until`` (")" or "`", or the end of the text); returns where it stopped."""
        text, n, bodies, open_ = self.text, len(self.text), [], 0
        while i < n:
            c = text[i]
            if m := PLAIN.match(text, i):
                self.add(m.group())
                i = m.end()
            elif c == "\n":
                self.end_command()
                i += 1
                for word, words, plain, strip in bodies:
                    i = self.here_document(i, word, words, plain, strip)
                bodies = []
            elif c in " \t\r":
                self.end_word()
                i += 1
            elif c == until and not open_:
                self.end_command()
                return i + 1
            elif c == "'":
                end = text.find("'", i + 1)
                end = n if end < 0 else end
                self.add(text[i + 1:end])
                i = end + 1
            elif c == '"':
                self.add("")
                i = self.in_quotes(i + 1)
            elif c == "\\":
                if text[i + 1:i + 2] != "\n":
                    self.add(text[i + 1:i + 2])
                i += 2
            elif c == "$":
                i = self.dollar(i)
            elif c == "`":
                i = self.backticks(i)
            elif c == "#":
                if self.word is None:
                    end = text.find("\n", i)
                    i = n if end < 0 else end
                else:
                    self.add(c)
                    i += 1
            elif c == "&" and text[i + 1:i + 2] == ">":
                i = self.skip_target(i + 2)
            elif c in ";&|()":
                open_ = max(0, open_ + (c == "(") - (c == ")"))
                self.end_command(pipe=c == "|" and text[i + 1:i + 2] != "|" and text[i - 1:i] != "|")
                i += 1
            elif c in "<>":
                i = self.redirect(i, bodies)
            else:
                self.add(c)
                i += 1
        self.end_command()
        for word, words, plain, strip in bodies:  # announced on the last line, and nothing follows
            self.here_document(n, word, words, plain, strip)
        return n

    # ── inside a word ──

    def in_quotes(self, i: int) -> int:
        """The rest of a double-quoted text: only ``$``, backticks and a few escapes mean anything in it."""
        text, n = self.text, len(self.text)
        while i < n:
            c = text[i]
            if m := QUOTED.match(text, i):
                self.add(m.group())
                i = m.end()
            elif c == '"':
                return i + 1
            elif c == "\\":
                nxt = text[i + 1:i + 2]
                self.add("" if nxt == "\n" else nxt if nxt in '"\\$`' else c + nxt)
                i += 2
            elif c == "$":
                i = self.dollar(i, inside=True)
            else:
                i = self.backticks(i)
        return n

    def dollar(self, i: int, inside: bool = False) -> int:
        """``inside``: within double quotes, where a variable stays one word."""
        text = self.text
        nxt = text[i + 1:i + 2]
        if nxt == "(":
            if text.startswith("$((", i):
                end = text.find("))", i)
                self.add("$((…))")
                return len(text) if end < 0 else end + 2
            self.add("$(…)")
            return self.inner(text, i + 2, ")")
        if nxt == "{":
            return self.braces(i)
        if nxt == "'" and not inside:
            end = i + 2
            while end < len(text) and text[end] != "'":
                end += 2 if text[end] == "\\" else 1
            self.add(re.sub(r"\\(.)", lambda m: ESCAPES.get(m.group(1), m.group(1)), text[i + 2:end], flags=re.S))
            return end + 1
        if nxt == '"' and not inside:
            return i + 1
        if m := NAME.match(text, i + 1):
            value = self.known.get(m.group())
            if value is None:
                self.add(text[i:m.end()])
            elif inside:
                self.add(value)
            else:
                self.spread(value)
            return m.end()
        self.add(text[i:i + 2] if nxt and nxt in "@*#?$!-0123456789" else "$")
        return i + (2 if nxt and nxt in "@*#?$!-0123456789" else 1)

    def braces(self, i: int) -> int:
        """``${NAME}``, ``${NAME:-default}``: filled in when known; a command inside it is read."""
        text, n, depth, end = self.text, len(self.text), 1, i + 2
        while end < n and depth:
            if text[end] == "\\":
                end += 1
            elif text.startswith("${", end):
                depth += 1
                end += 1
            elif text[end] == "}":
                depth -= 1
            elif text.startswith("$(", end):
                end = self.inner(text, end + 2, ")") - 1
            end += 1
        inside = text[i + 2:end - 1]
        m = NAME.match(inside)
        rest = inside[m.end():] if m else ""
        if m and m.group() in self.known and rest[:1] in ("", ":"):
            self.add(self.known[m.group()])
        elif m and rest.startswith((":-", "-")) and "$" not in rest and "`" not in rest:
            self.add(rest.lstrip(":")[1:])
        else:
            self.add(text[i:end])
        return end

    def backticks(self, i: int) -> int:
        text, end = self.text, i + 1
        while end < len(text) and text[end] != "`":
            end += 2 if text[end] == "\\" else 1
        self.add("$(…)")
        self.inner(re.sub(r"\\([`\\$])", r"\1", text[i + 1:end]), 0, "")
        return end + 1

    def inner(self, text: str, i: int, until: str) -> int:
        """Commands inside this one: read by the same rules, into the same list. What they set stays with them."""
        if self.depth >= MAX_DEPTH:
            end = text.find(until, i) if until else -1
            return len(text) if end < 0 else end + 1
        reader = type(self)(text, self.depth + 1, dict(self.known), self.runs)
        return reader.read(i, until)

    # ── redirections and here-documents ──

    def skip_target(self, i: int) -> int:
        """Past the file a redirection names. Commands inside it (``> >(tee log)``) are read."""
        kept, self.words, self.word = (self.words, self.word), [], None
        text, n = self.text, len(self.text)
        while i < n and text[i] in " \t":
            i += 1
        while i < n and text[i] not in " \t\n;&|()<>":
            if m := PLAIN.match(text, i):
                i = m.end()
            elif text[i] == "'":
                end = text.find("'", i + 1)
                i = n if end < 0 else end + 1
            elif text[i] == '"':
                i = self.in_quotes(i + 1)
            elif text[i] == "$":
                i = self.dollar(i, inside=True)
            elif text[i] == "`":
                i = self.backticks(i)
            else:
                i += 2 if text[i] == "\\" else 1
        self.words, self.word = kept
        return i

    def redirect(self, i: int, bodies: list) -> int:
        text = self.text
        if self.word is not None and "".join(self.word).isdigit():
            self.word = None  # the 2 of ``2>&1``
        if text[i + 1:i + 2] == "(":  # <(...) and >(...): a command whose output or input is used as a file
            self.add("/dev/fd/63")
            return self.inner(text, i + 2, ")")
        self.end_word()
        if text.startswith("<<<", i):
            kept, self.words = self.words, []
            i = self.one_word(i + 3)
            data = self.words[0] if self.words else ""
            self.words = kept
            if takes_script(self.trimmed(list(kept))):
                self.inner(data, 0, "")
            return i
        if text.startswith("<<", i):
            strip = text[i + 2:i + 3] == "-"
            i += 3 if strip else 2
            while text[i:i + 1] in (" ", "\t"):
                i += 1
            m = re.compile(r"'([^'\n]*)'|\"([^\"\n]*)\"|\\?([^\s;&|()<>'\"]+)").match(text, i)
            if not m:
                return i
            plain = m.group(3) is not None and not text.startswith("\\", i)  # unquoted: $(...) in the body runs
            bodies.append((next(g for g in m.groups() if g is not None), self.words, plain, strip))
            return m.end()
        i += 1
        while text[i:i + 1] in (">", "&", "|", "<"):
            i += 1
        return self.skip_target(i)

    def one_word(self, i: int) -> int:
        """Read just the next word (what a ``<<<`` hands over)."""
        text, n = self.text, len(self.text)
        while i < n and text[i] in " \t":
            i += 1
        while i < n and text[i] not in " \t\n;&|()<>":
            if m := PLAIN.match(text, i):
                self.add(m.group())
                i = m.end()
            elif text[i] == "'":
                end = text.find("'", i + 1)
                end = n if end < 0 else end
                self.add(text[i + 1:end])
                i = end + 1
            elif text[i] == '"':
                i = self.in_quotes(i + 1)
            elif text[i] == "$":
                i = self.dollar(i, inside=True)
            elif text[i] == "`":
                i = self.backticks(i)
            else:
                self.add(text[i + 1:i + 2] if text[i] == "\\" else text[i])
                i += 2 if text[i] == "\\" else 1
        self.end_word()
        return i

    def here_document(self, i: int, word: str, words: list[str], plain: bool, strip: bool) -> int:
        """The lines up to ``word``: data, unless a shell reads them. In an unquoted one, ``$(...)`` runs."""
        text, n, start = self.text, len(self.text), i
        while i < n:
            end = text.find("\n", i)
            end = n if end < 0 else end
            line = text[i:end]
            if (line.lstrip("\t") if strip else line).rstrip("\r") == word:
                break
            i = end + 1
        else:
            end = i = n
        body, words = text[start:i], self.trimmed(list(words))
        if takes_script(words):
            self.inner(body, 0, "")
        elif any(r.words == ["cat"] for r in self.runs[-2:]) and words == ["cat"] and takes_script(self.runs[-1].words):
            self.inner(body, 0, "")  # cat <<EOF | bash
        elif plain and ("$(" in body or "`" in body) and self.depth < MAX_DEPTH:
            reader = type(self)(body.replace('"', "'"), self.depth + 1, dict(self.known), self.runs)
            reader.in_quotes(0)
        return min(end + 1, n)


def takes_script(words: list[str]) -> bool:
    """Does this command read a script from its input: ``bash``, ``sudo bash -s``, ``ssh host`` and the like?"""
    rest = [w for w in words if not ASSIGNMENT.match(w)]
    while rest and program(rest[0]) in ("sudo", "doas", "env", "exec", "command", "time", "nohup"):
        rest = rest[1:]
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in ("-u", "-g") else rest[1:]
    if not rest:
        return False
    options = [w for w in rest[1:] if w.startswith("-")]
    others = [w for w in rest[1:] if not w.startswith("-")]
    if program(rest[0]) in SHELLS:
        return not any(re.fullmatch(r"-[a-z]*c[a-z]*", o) for o in options) and (not others or "-s" in options)
    if program(rest[0]) == "ssh":
        far = remote(rest[1:])
        return not far or takes_script(far)
    return False


def remote(args: list[str]) -> list[str]:
    """What ``ssh`` runs on the other machine: the words after its options and the host."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if len(args[i]) == 2 and args[i][1] in "bcDEeFIiJLlmOopQRSWw" else 1
    return args[i + 2:] if args[i + 1:i + 2] == ["--"] else args[i + 1:]


class _PowerShell(_Reader):
    def trimmed(self, words: list[str]) -> list[str]:
        while words:
            head = words[0].lower()
            if head in RESERVED_PS:
                words = words[1:]
            elif re.match(r"(\[[\w.\[\]]+\])?\$", head) and len(words) > 1 and words[1] in ("=", "+="):
                if len(words) == 3 and "$(" not in words[2]:
                    self.known[head.removeprefix("$").removeprefix("env:").upper()] = words[2]
                words = words[2:]
                if len(words) == 1 and words[0].startswith("$"):
                    return []
            else:
                break
        if words and (value := self.known.get(words[0].removeprefix("$").upper())) and words[0].startswith("$"):
            words = [value, *words[1:]]  # & $kubectl get pods
        return words

    def read(self, i: int, until: str) -> int:
        text, n = self.text, len(self.text)
        while i < n:
            c = text[i]
            if m := PLAIN_PS.match(text, i):
                self.add(m.group())
                i = m.end()
            elif c == "\n":
                self.end_command()
                i += 1
            elif c in " \t\r":
                self.end_word()
                i += 1
            elif c == until:
                self.end_command()
                return i + 1
            elif c == "'":
                i = self.single(i + 1)
            elif c == '"':
                self.add("")
                i = self.double(i + 1)
            elif c == "`":
                if text[i + 1:i + 3] == "\r\n":
                    i += 1
                elif text[i + 1:i + 2] != "\n":
                    self.add(text[i + 1:i + 2])
                i += 2
            elif c == "@" and text[i + 1:i + 2] in ("'", '"'):
                i = self.here_string(i)
            elif c == "$":
                i = self.dollar(i)
            elif c == "#" and self.word is None:
                end = text.find("\n", i)
                i = n if end < 0 else end
            elif text.startswith("<#", i):
                end = text.find("#>", i)
                i = n if end < 0 else end + 2
            elif c == "=" and len(self.words) == (0 if self.word else 1) and "".join(self.word or self.words).startswith("$"):
                self.end_word()
                self.words.append("=")
                i += 1
            elif c == "&" and self.word is None and not self.words:
                i += 1  # the call operator: & "C:\Program Files\...\kubectl.exe"
            elif c in ";|&(){}":
                self.end_command(pipe=c == "|" and text[i + 1:i + 2] != "|" and text[i - 1:i] != "|")
                i += 1
            elif c in "<>":
                if self.word is not None and "".join(self.word) in ("1", "2", "3", "4", "5", "6", "*"):
                    self.word = None
                self.end_word()
                i += 1
                while text[i:i + 1] in (">", "&", " "):
                    i += 1
                while i < n and text[i] not in " \t\r\n;|&(){}":
                    i += 1
            else:
                self.add(c)
                i += 1
        self.end_command()
        return n

    def single(self, i: int) -> int:
        text, n = self.text, len(self.text)
        self.add("")
        while i < n:
            end = text.find("'", i)
            end = n if end < 0 else end
            self.add(text[i:end])
            if text[end + 1:end + 2] != "'":
                return end + 1
            self.add("'")
            i = end + 2
        return n

    def double(self, i: int, stop: int | None = None) -> int:
        """A double-quoted text (or, up to ``stop``, a here-string): variables are filled in and ``$(...)`` runs."""
        text, n = self.text, len(self.text) if stop is None else stop
        while i < n:
            c = text[i]
            if m := QUOTED_PS.match(text, i, n):
                self.add(m.group())
                i = m.end()
            elif c == '"' and stop is None:
                if text[i + 1:i + 2] != '"':
                    return i + 1
                self.add('"')
                i += 2
            elif c == "`":
                self.add(text[i + 1:i + 2])
                i += 2
            elif c == "$":
                i = self.dollar(i)
            else:
                self.add(c)
                i += 1
        return n

    def here_string(self, i: int) -> int:
        """``@'`` … ``'@`` and ``@"`` … ``"@``: a text over several lines; only in the second do variables mean anything."""
        text, start = self.text, self.text.find("\n", i)
        self.add("")
        if start < 0:
            return len(text)
        end = text.find("\n" + text[i + 1] + "@", start)
        end = len(text) if end < 0 else end
        if text[i + 1] == '"':
            self.double(start + 1, end)
        else:
            self.add(text[start + 1:end])
        return end + 3

    def dollar(self, i: int) -> int:
        text = self.text
        if text.startswith("$(", i):
            self.add("$(…)")
            if self.depth >= MAX_DEPTH:
                end = text.find(")", i)
                return len(text) if end < 0 else end + 1
            return type(self)(text, self.depth + 1, dict(self.known), self.runs).read(i + 2, ")")
        m = re.compile(r"\$(?:\{(?:env:)?(\w+)\}|(?:env:)?(\w+)|[?$^_])", re.I).match(text, i)
        if not m:
            self.add("$")
            return i + 1
        value = self.known.get((m.group(1) or m.group(2) or "").upper())
        # at the start of a command it is being set or looked at, not used
        self.add(value if value is not None and (self.words or self.word) else m.group())
        return m.end()
