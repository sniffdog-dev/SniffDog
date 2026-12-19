"""Masking for what an agent reads from a cluster: settings, command lines, config files, logs.

A value is hidden when the name it sits under says it is a secret (``DB_PASSWORD``, ``--api-key``), or when its shape
says so (a password in a URL, a token, a private key, a long random string). Secrets themselves are never read; this
is for credentials people put somewhere else. It favours hiding: a false positive costs a ``[REDACTED]``.
"""

from __future__ import annotations

import json
import math
import re

from .redaction import MARK, host_and_port, redact_text

_SECRET_WORD = (r"(?:passw(?:or)?d|passwd|passphrase|pass|pwd|(?<![A-Za-z])pw(?![A-Za-z])|(?-i:(?<=[a-z])Pw(?![a-z]))|"
                r"secret|token|api[_.-]?key|access[_.-]?key|key|"
                r"credentials?|creds?|auth|salt|cert|dsn|conn(?:ection)?[_.-]?str(?:ing)?|session|cookie|signature|"
                r"signing|otp|license|webhook|htpasswd|kubeconfig)")
_SECRET_NAME = re.compile(rf"(?i){_SECRET_WORD}|(?:^|[_.-])pin(?:$|[_.-])")

_BOOLEANS = frozenset({"true", "false", "yes", "no", "on", "off", "enabled", "disabled", "none", "null"})
_PATH_NAMES = re.compile(r"(?i)[_.-](file|path|dir|directory)$")
_ADDRESS_NAMES = re.compile(r"(?i)[_.-](url|uri|host|hostname|endpoint|addr|address|port|service)$")
_PLAIN_ADDRESS = re.compile(r"(?i)^(?:[a-z][a-z0-9+.-]*://)?[a-z0-9.-]+(?::\d{1,5})?(?:/[\w./-]*)?$")
_PLAIN_PATH = re.compile(r"^/[\w./-]*$")

_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/?#\"']+@")
_DSN = re.compile(r"\b[\w.-]+:[^\s:/]+@(?=(?:tcp|udp|unix)\()")
# user:password@ where the password holds / # or ?: a colon followed by digits alone is a port, not a password
_USERPASS_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s/?#:@\"']*:(?!\d{1,5}(?:[/?#]|$|[\s\"']))[^\s\"']*@")
# the same without a scheme (a broker list, a bootstrap address): only where a host and port follow
_USERPASS_HOST = re.compile(r"(?<![\w/.@:-])[A-Za-z][\w.-]*:[^\s:/@\"']+@(?!sha\d)(?=[\w.-]+:\d{1,5}\b)")
_WEBHOOK = re.compile(r"(?i)(https://(?:hooks\.slack\.com/(?:services|workflows|triggers)|discord(?:app)?\.com/api/webhooks|"
                      r"[\w.-]+\.webhook\.office\.com/webhookb2)/)[^\s\"'<>]+")
_KEY_SHAPES = re.compile(r"\bSG\.[\w-]{16,}\.[\w-]{16,}|\b[rs]k_(?:live|test)_[A-Za-z0-9]{8,}")
# a list under a name that says secret: every entry of it
_LIST = re.compile(rf"(?i)([\w.-]*{_SECRET_WORD}[\w.-]*)(\\*[\"']?\s*[:=]\s*)\[(?!REDACTED\])[^\[\]{{}}]*\]")
# the second quoted string of a line holding two: pgbouncer's userlist
_USERLIST = re.compile(r'(?m)^([ \t]*"[^"\n]*"[ \t]+)"[^"\n]+"(?=[ \t]*(?:$|"))')
# a Redis ACL entry ("user name on >password ..."), in a file or given to ACL SETUSER
_ACL = re.compile(r"(?im)^(?:[ \t]*user[ \t]+\S+[ \t]+(?:on|off|nopass|resetpass|reset|[>#<~&+@-])"
                  r"|.*\bacl[ \t]+setuser[ \t]).*$")
_ACL_PASSWORD = re.compile(r"(?<=[ \t])([>#<])\S+")
# name=value or name: value anywhere in a text, when the name says secret
_PAIR = re.compile(rf"(?i)([\w.-]*{_SECRET_WORD}[\w.-]*)([\"']?\s*[:=]\s*)"
                   r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;&}<>]+)")
_ASSIGNED = re.compile(rf"(?i)([\w.-]*{_SECRET_WORD}[\w.-]*)([\"']?=)"
                       r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;&}<>]+)")  # name=value only: prose says "auth: failed"
_FLAG = re.compile(rf"(?i)(--?[\w-]*{_SECRET_WORD}[\w-]*)([ \t]+)(?!-)(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|]+)")
_USER_PASS = re.compile(r"(?<![\w-])(-u|--user)([ \t=]+)([^\s:;&|]+:[^\s;&|]+)")
_REDIS = re.compile(r"(\bredis-cli\b[^\n;&|]*?\s-a[ \t]+)([^\s;&|]+)")
_SSHPASS = re.compile(r"(\bsshpass\b[^\n;&|]*?\s-p[ \t]*)([^\s;&|]+)")
_MYSQL = re.compile(r"(\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n;&|]*?\s-p)([^\s;&|]+)")
_MONGO = re.compile(r"(\bmongo(?:sh|dump|restore|export|import)?\b[^\n;&|]*?\s(?:-p|--password)[ \t=]*)(?!-)([^\s;&|]+)")
_HTPASSWD = re.compile(r"(\bhtpasswd\b[^\n;&|>]*?\s-[A-Za-z0-9]*b[A-Za-z0-9]*\b[^\n;&|>]*?[ \t])"
                       r"([^\s;&|>\"']+|'[^'\n]*'|\"[^\"\n]*\")(?=[ \t]*(?:$|[;&|>\n\"']))", re.M)
_EXPORT = re.compile(rf"(?i)(\b(?:export|setenv|set|declare[ \t]+-x)[ \t]+\$?[\w.-]*{_SECRET_WORD}[\w.-]*[ \t]+)"
                     r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s;&|=]+)")
# echo x | docker login --password-stdin: what is piped into a login is the password
_PIPED = re.compile(r"(\b(?:echo|printf)\b[^\n;&|]*?[ \t])(\"[^\"\n]*\"|'[^'\n]*'|[^\s|;&]+)"
                    r"(?=[ \t]*\|[^\n]*(?:--password-stdin|--token-stdin|--with-token|"
                    r"\b(?:docker|podman|helm|oc|az|crane|skopeo|buildah|nerdctl)\b[^\n;&|]*\blogin\b))")
_LONG = re.compile(r"(?<![\w+/.-])[A-Za-z0-9+/_-]{24,}={0,2}(?![\w+/=-])")
_HEX = re.compile(r"(?<![\w:])[0-9a-fA-F]{32,}(?!\w)")

_SHELLS = frozenset({"sh", "bash", "ash", "dash", "zsh"})
_PROGRAM_FLAGS = {"redis-cli": {"-a"}, "sshpass": {"-p"}, "mongo": {"-p"}, "mongosh": {"-p"}}
_MYSQL_PROGRAMS = frozenset({"mysql", "mysqldump", "mysqladmin", "mariadb"})
_CONFIG_FILE = re.compile(r"(?i)\.(conf|cnf|yaml|yml|json|properties|ini|toml|cfg|xml|env|sh)$")


def secret_name(name: str) -> bool:
    return bool(_SECRET_NAME.search(name or ""))


def _harmless(name: str, value: str) -> bool:
    """A value under a secret-sounding name that plainly is not one: a switch, a path to a file, an address."""
    if value.strip().lower() in _BOOLEANS:
        return True
    if _PATH_NAMES.search(name):
        return bool(_PLAIN_PATH.match(value))
    if _ADDRESS_NAMES.search(name) and not re.search(r"(?i)webhook|dsn|conn", name):
        return bool(_PLAIN_ADDRESS.match(value)) and not _looks_random(value)
    return False


def _entropy(text: str) -> float:
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in (text.count(ch) for ch in set(text)))


def _looks_random(token: str) -> bool:
    if token.startswith("/") or "//" in token:
        return False
    mixed = any(c.islower() for c in token) and any(c.isupper() for c in token) and any(c.isdigit() for c in token)
    return len(token) >= 24 and mixed and _entropy(token) >= 3.7


def mask_text(text: str, *, random: bool = True) -> str:
    """Any text with what looks like a credential in it replaced. ``random=False`` leaves long random strings that
    nothing names: in logs they are mostly request and trace ids."""
    if not text:
        return text
    text = _USERPASS_URL.sub(rf"\1{MARK}@", text)
    text = _USERINFO.sub(rf"\1{MARK}@", text)
    text = _DSN.sub(f"{MARK}@", text)
    text = _USERPASS_HOST.sub(f"{MARK}@", text)
    text = _WEBHOOK.sub(rf"\1{MARK}", text)
    text = _KEY_SHAPES.sub(MARK, text)
    text = _LIST.sub(rf"\1\2{MARK}", text)
    text, _ = redact_text(text)
    for pattern in (_REDIS, _SSHPASS, _MYSQL, _MONGO, _HTPASSWD):
        text = pattern.sub(rf"\g<1>{MARK}", text)
    text = _EXPORT.sub(_piece, text)
    text = _PIPED.sub(_piece, text)
    text = _ACL.sub(lambda m: _ACL_PASSWORD.sub(rf"\1{MARK}", m.group(0)), text)
    text = _USER_PASS.sub(rf"\1\2{MARK}", text)
    text = _FLAG.sub(rf"\1\2{MARK}", text)
    if not random:
        return _ASSIGNED.sub(_pair, text)
    text = _PAIR.sub(_pair, text)
    text = _HEX.sub(MARK, text)
    return _LONG.sub(lambda m: MARK if _looks_random(m.group(0)) else m.group(0), text)


def _piece(m: re.Match) -> str:
    """A secret given as its own word: "$VAR" only names one."""
    value = m.group(2)
    return m.group(0) if value.strip("\"'").startswith("$") else f"{m.group(1)}{MARK}"


def _pair(m: re.Match) -> str:
    name, between, value = m.group(1), m.group(2), m.group(3)
    bare = value.strip("\"'")
    if not bare or bare.startswith(("[REDACTED", MARK[:-1])) or _harmless(name, bare) or host_and_port(
            m, between.strip(), bare):
        return m.group(0)
    quote = value[0] if value[0] in "\"'" else ""
    return f"{name}{between}{quote}{MARK}{quote}"


ERROR_LIMIT = 500


def _without_dumps(text: str) -> str:
    """An API server's message without the objects it quotes back: they arrive as quoted JSON or Go structs, and hold
    every setting. What it could not finish reading is dropped."""
    out: list[str] = []
    i, depth, n = 0, 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if not depth:
                if j >= n:
                    out.append('"…')
                    break
                value = "".join(out).rstrip().endswith("value:")  # "Invalid value: "…"": whatever was written
                out.append('"…"' if value or j - i > 60 else text[i:j + 1])
            i = j + 1
            continue
        if not depth and text.startswith("map[", i):
            level, i = 1, i + 4
            while i < n and level:
                level += {"[": 1, "]": -1}.get(text[i], 0)
                i += 1
            out.append("map[…]")
            continue
        if ch == "{":
            if not depth:
                out.append("{…}")
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        elif not depth:
            out.append(ch)
        i += 1
    return "".join(out)


def error_words(exc: BaseException) -> str:
    """An error as it may be passed on: the status and the server's message, without headers, body or the object the
    message quotes, masked and short."""
    if getattr(exc, "status", None) is not None and hasattr(exc, "body"):
        try:
            message = str(json.loads(exc.body).get("message") or "")
        except (TypeError, ValueError, AttributeError):
            message = ""
        text = f"({exc.status}) {getattr(exc, 'reason', '') or ''}: {message}".rstrip(": ")
    else:
        text = str(exc)
    text = mask_text(" ".join(_without_dumps(text).split()))
    return text if len(text) <= ERROR_LIMIT else text[:ERROR_LIMIT - 1] + "…"


def mask_value(name: str, value: str | None) -> str | None:
    """One named setting (an env var, a header, a flag's value)."""
    if value is None or value == "":
        return value
    if secret_name(name):
        if _harmless(name, value):
            return value
        # a URL still says where it points once the password is out of it
        stripped = _USERINFO.sub(rf"\1{MARK}@", _USERPASS_URL.sub(rf"\1{MARK}@", value))
        if stripped != value and _ADDRESS_NAMES.search(name):
            return mask_text(value)
        return MARK
    return mask_text(value)


def mask_args(args: list, program: str = "") -> list[str]:
    """A command line, element by element (never fewer or more elements than it has)."""
    out: list[str] = []
    program = program or (str(args[0]) if args else "")
    program = program.rsplit("/", 1)[-1]
    hide_next = False
    for raw in args:
        arg = str(raw)
        if hide_next:
            hide_next = False
            if not arg.startswith("-"):
                out.append(MARK)
                continue
        if program in _MYSQL_PROGRAMS and arg.startswith("-p") and len(arg) > 2:
            out.append(f"-p{MARK}")
            continue
        flag, eq, value = arg.partition("=")
        script = program in _SHELLS and out and out[-1].startswith("-") and out[-1].endswith("c")
        if eq and not script and re.fullmatch(r"--?[\w.-]+|[A-Za-z_][\w.-]*", flag):
            out.append(f"{flag}={mask_value(flag.lstrip('-'), value) or ''}")
            continue
        if re.fullmatch(r"--?[\w-]+", arg):
            word = arg.lstrip("-")
            if (len(word) > 1 and secret_name(word) and not _PATH_NAMES.search(word)) or arg in _PROGRAM_FLAGS.get(
                    program, ()):
                hide_next = True
            out.append(arg)
            continue
        if out and out[-1] in ("-u", "--user") and ":" in arg:
            out.append(MARK)
            continue
        out.append(mask_text(arg))
    if program == "htpasswd" and len(out) > 2 and any(re.fullmatch(r"-[A-Za-z0-9]*b[A-Za-z0-9]*", a) for a in out):
        out[-1] = MARK  # -b takes the password as the last argument
    return out


def _mask_lines(text: str) -> str:
    out: list[str] = []
    text = _LIST.sub(rf"\1\2{MARK}", text)
    deeper: int | None = None  # hiding a block: every line indented more than this
    listed = False  # the block may also be a list at the key's own indent
    value_next = False  # the last line named a secret; this one may carry its value
    for line in text.split("\n"):
        indent = len(line) - len(line.lstrip())
        if deeper is not None:
            entry_of_list = listed and indent == deeper and line.lstrip().startswith("- ")
            if not line.strip() or indent > deeper or entry_of_list:
                dash = "- " if line.lstrip().startswith("- ") else ""
                out.append(" " * indent + dash + MARK if line.strip() else line)
                continue
            deeper = None
        named = re.match(r"\s*(?:-\s*)?[\"']?name[\"']?\s*[:=]\s*[\"']?([\w.-]+)", line)
        if value_next:
            value = re.match(r"(\s*(?:-\s*)?[\"']?value[\"']?\s*[:=]\s*)\S.*", line)
            value_next = False
            if value:
                out.append(value.group(1) + MARK)
                continue
        if named and secret_name(named.group(1)):
            value_next = True
        entry = re.match(r"(\s*(?:-\s*)?(?:export\s+)?[\"']?)([\w.-]+)([\"']?\s*[:=]\s*)(.*)$", line)
        if entry and secret_name(entry.group(2)):
            head, key, between, value = entry.groups()
            bare = value.strip().rstrip(",").strip("\"'")
            if bare in ("", "|", ">", "|-", ">-", "|+", ">+", "[", "{"):  # the value is in the lines that follow
                deeper, listed = indent, bare == ""
                out.append(line)
                continue
            if not bare.startswith(MARK[:-1]) and not _harmless(key, bare):
                out.append(f"{head}{key}{between}{MARK}")
                continue
        words = line.split()
        if len(words) == 2 and not line.rstrip().endswith((":", "{")) and secret_name(words[0]) and (
                words[0].replace("-", "").replace("_", "").isalnum()) and not _harmless(words[0], words[1]):
            out.append(f"{' ' * indent}{words[0]} {MARK}")
            continue
        line = re.sub(rf"(?i)<([\w.-]*{_SECRET_WORD}[\w.-]*)>[^<]+</", rf"<\1>{MARK}</", line)
        out.append(mask_text(line))
    return "\n".join(out)


def mask_config(key: str, text: str) -> str:
    """One entry of a ConfigMap: a single setting or a whole file."""
    if not text:
        return text
    text = _USERLIST.sub(rf'\1"{MARK}"', text)
    structured = bool(re.search(r"[:=]", text))
    if secret_name(key) and not (_CONFIG_FILE.search(key) and structured):
        return MARK if not _harmless(key, text) else text
    text = re.sub(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", MARK, text,
                  flags=re.S)
    if "\n" not in text and not _CONFIG_FILE.search(key):
        return mask_value(key, text) or ""
    return _mask_lines(text)


def contains_mask(value) -> bool:
    """Whether a proposed change carries the mask: writing it back would destroy the real value."""
    if isinstance(value, str):
        return MARK in value
    if isinstance(value, dict):
        return any(contains_mask(k) or contains_mask(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_mask(v) for v in value)
    return False
