"""Secret redaction for anything that leaves the machine: fix reports, shares, exports.

Reports carry log lines, alert annotations and free-text notes, any of which can hold a
credential. Redaction runs before a report is hashed, so the shared artifact and the audit
record are the same (redacted) bytes. Patterns favour recall: a false positive costs a
"[REDACTED]" in a report, a false negative leaks a secret.
"""

from __future__ import annotations

import re

MARK = "[REDACTED]"

_ALREADY = re.compile(r"\[REDACTED\][\]})]*")  # hidden already: what closes around it stays

# A name is looked for from the beginning of a word only, looked at once for a word that says secret, and read to its end in one
# go: the result is the same as trying every letter and every such word of it, and a word of a hundred thousand letters (a token,
# an image in a log, a value somebody made to be slow) takes no time.
_WORD = r"(?<![\w.-])"


def named(words: str) -> str:
    """A name with one of these words in it."""
    return rf"(?=[\w.-]*{words})[\w.-]++"


_NAMED = named(r"(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|client[_-]?secret"
               r"|credentials?|auth(?!ors?(?!\w)))")

# What stands in quotes ends at its closing quote, whatever is in it (or where the line was cut off)
_QUOTED = r"[$bBrRuUfF]{0,2}(?:\"(?:[^\"\\\n]|\\.)*+\"?|'(?:[^'\\\n]|\\.)*+'?)"
_BLOCK = r"[|>][-+\d]{0,2}[ \t]*\n(?:[ \t]+[^\n]*(?:\n|\Z))++"  # YAML: password: |
# the rest of a header: up to the quote that closes it, with the quoted values it may have itself
_REST = r"(?:=\\*+[\"'][^\"'\\\n]*+\\*+[\"']|[^\"'\\\n])*+"
_VALUE = r"(?:[^\s\"'\\,;]|\\(?![\"'\\]))+"
_SCHEMES = r"(?:bearer|basic|token|jwt|bot|splunk|negotiate|ntlm|hmac|sharedkey(?:lite)?|sso-key|(?:[a-z]+-?)?(?:api[_-]?|genie)?key)"

_AUTHORIZATION = re.compile(rf"(?i)\b((?:proxy-)?authorization\\*[\"']?\s*[:=]\s*\\*[\"']?)(?:({_SCHEMES}[ \t]+)({_VALUE})"
                            rf"|((?:digest|oauth|hawk|signature|aws4-[\w-]+)[ \t]+)({_REST})"
                            rf"|({_VALUE})([ \t]+(?=[^\s\"',;]*[A-Z\d+/=]){_VALUE})?)")


def _authorization(m: re.Match) -> str:
    """The scheme stays, when it is one: whatever comes after it is the secret."""
    value = m[3] or m[5] or m[6]
    if value.startswith(MARK):
        return m[0]
    return f"{m[1]}{m[2] or m[4] or ''}{MARK}"

# credentials embedded in URLs: scheme://user:pass@host. The password may hold / # ? or @; a colon followed by digits alone is a port
_URL_PASSWORD = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,200}://)[^\s/?#:@\"']*:(?!\d{1,5}(?:[/?#]|$|[\s\"']))[^\s\"']*@")
_URL_USER = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,200}://)(?!git@|\[REDACTED\]@)[^\s/?#\"']+@")
_STRETCH = re.compile(r"[^\s\"']++")


def without_logins(text: str) -> tuple[str, int]:
    """(the text without the logins in its addresses, how many there were). Whatever has no space and no quote in it is looked at up
    to its last @ only: after that there is none to be found, and every "https://" of a long one would look for it to the end."""
    if "@" not in text or "://" not in text:
        return text, 0
    count = 0

    def hide(m: re.Match) -> str:
        nonlocal count
        at = m[0].rfind("@") + 1
        head = m[0][:at]
        if "://" not in head:
            return m[0]
        for pattern in (_URL_PASSWORD, _URL_USER):
            head, n = pattern.subn(r"\1" + MARK + "@", head)
            count += n
        return head + m[0][at:]

    return _STRETCH.sub(hide, text), count


_PATTERNS: list[tuple] = [  # what to look for and what stands there afterwards; or None, and a function that does both
    # PEM private keys (multi-line)
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)", re.S), MARK),
    (None, without_logins),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,200}://)[^\s:/@]+:[^\s@/]+@"), r"\1" + MARK + "@"),  # with a quote in the password
    (re.compile(r"(?<![\w.-])[\w.-]++:[^\s:/]+@(?=(?:tcp|udp|unix)\()"), MARK + "@"),  # bob:x@tcp(db:3306)/shop
    # the same without a scheme (a broker list, a bootstrap address): only where a host and port follow
    (re.compile(r"(?<![\w/.@:-])[A-Za-z][\w.-]*:[^\s:/@\"']+@(?!sha\d)(?=[\w.-]+:\d{1,5}\b)"), MARK + "@"),
    # an address that whoever knows it may write to
    (re.compile(r"(?i)(https://(?:hooks\.slack\.com/(?:services|workflows|triggers)|discord(?:app)?\.com/api/webhooks|"
                r"[\w.-]+\.webhook\.office\.com/webhookb2)/)(?!\[REDACTED)[^\s\"'<>]+"), r"\1" + MARK),
    # bearer/basic tokens anywhere, and headers: Authorization with its scheme, cookies
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MARK),
    (_AUTHORIZATION, _authorization),
    (re.compile(rf"(?i)\b((?:set-)?cookie\\*[\"']?\s*[:=]\s*\\*[\"']?)(?=[^\s=;\"'\\\[]+=){_REST}"), r"\1" + MARK),
    # JSON Web Tokens
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"), MARK),
    # well-known token formats
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MARK),  # AWS access key id
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), MARK),  # AWS temporary key id
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"), MARK),  # GitHub
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"), MARK),
    (re.compile(r"\bx(?:ox[abeposr]|app)-[A-Za-z0-9-]{10,}\b"), MARK),  # Slack
    (re.compile(r"\bSG\.[\w-]{16,}\.[\w-]{16,}|\b(?:[rs]k_(?:live|test)|whsec)_[A-Za-z0-9]{8,}"), MARK),  # SendGrid, Stripe
    (re.compile(r"\b(?:npm|glsa|glc|gsk|dckr_pat|dop_v1|doo_v1|shpat|sntry[su]|lin_api|pypi)[_-][A-Za-z0-9_+/=-]{20,}"), MARK),  # npm, Grafana, Groq, ...
    (re.compile(r"\bgl(?:pat|rt|dt|ptt|cbt|soat|agent)-[\w-]{20,}"), MARK),  # GitLab
    (re.compile(r"\bhv[sbr]\.[\w-]{20,}|\bNRAK-[A-Z0-9]{20,}|\bATATT[\w=-]{20,}|\bdapi[0-9a-f]{32}\b"), MARK),  # Vault, New Relic, Atlassian, Databricks
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b"), MARK),  # OpenAI / Anthropic style
    (re.compile(r"\bKGAT_[A-Za-z0-9]{16,}\b"), MARK),  # Kaggle
    (re.compile(r"\bsd[a-z]_[\w.-]{16,}"), MARK),  # our own
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), MARK),  # Hugging Face
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b|\b(?:AQ|ya29)\.[\w-]{20,}(?:\.[\w-]+)*|\bGOCSPX-[\w-]{20,}|(?<![\w/])1//0[\w-]{20,}"), MARK),  # Google: key, new key, login, secret, refresh
    (re.compile(r"\b(?:xai|pplx|nvapi|tskey-[a-z]+)-[\w-]{20,}|\bcsk-[a-z0-9]{30,}\b|\b(?:r8|fw|oc(?:_sk)?)_[A-Za-z0-9]{20,}\b|\bABSK[A-Za-z0-9+/]{40,}={0,2}"), MARK),  # other models; Tailscale; Bedrock
    (re.compile(r"\bcf(?:k|ut|at)_[A-Za-z0-9]{40,}\b|\bdp\.[a-z]{2,5}\.(?:[\w-]+\.)?[A-Za-z0-9]{40,}\b|\b\d{8,10}:AA[\w-]{32,}"), MARK),  # Cloudflare, Doppler, Telegram
    # JSON inside a JSON string: {"body":"{\"password\":\"x\"}"}, at any depth of escaping
    (re.compile(rf'(?i){_WORD}(?=[\w.-]++\\+")({_NAMED}\\+"\s*:\s*\\+")(?!\[REDACTED)((?:(?!\\+").)+)'), r"\1" + MARK),
    (re.compile(rf'(?i){_WORD}(?=[\w.-]++\\+")({_NAMED}\\+"\s*:\s*)(?![\\\[{{\s]|(?:null|true|false)\b)([^\s,}}\]\\"]+)'), r"\1" + MARK),
    # a setting written as {"name": "DB_PASSWORD", "value": "x"}, escaped or not
    (re.compile(rf'(?i)(?<!\\)(\\*"name\\*"\s*:\s*\\*"{_NAMED}\\*"\s*,\s*\\*"value\\*"\s*:\s*\\*")(?!\[REDACTED)'
                r'((?:(?!\\*").)+)'), r"\1" + MARK),
    # key=value / key: value pairs whose key names a secret ("unauthorized: ..." is an answer, not a name)
    (re.compile(rf"(?i)(?:{_WORD}(?!unauthorized\b)|(?<=(?<![\w.-])unauthorized[.-]))(?=[\w.-]++[\"']?\s*[:=])({_NAMED})([\"']?\s*[:=]\s*)"
                rf"({_QUOTED}|{_BLOCK}|[^\s\"',;&]+)"), lambda m: _hidden(m)),
]


def _hidden(m: re.Match) -> str:
    """name=value without the value. What stood in quotes stays in quotes, so that the rest can still be read."""
    name, between, value = m[1], m[2], m[3]
    quoted = re.match(r"[$bBrRuUfF]{0,2}([\"'])", value)
    quote = quoted[1] if quoted else ""
    bare = value[quoted.end():].removesuffix(quote) if quoted else value
    if not bare or _ALREADY.fullmatch(bare) or host_and_port(m, between, value):
        return m[0]
    if name.lower().endswith("authorization") and m.string[m.end():].lstrip(" \t").startswith(MARK) and re.fullmatch(rf"(?i){_SCHEMES}|digest|oauth|hawk|signature|aws4-[\w-]+", bare):
        return m[0]  # only the scheme: the secret after it is hidden already
    closed = quote if quote and len(value) > quoted.end() and value.endswith(quote) else ""
    return f"{name}{between}{quote}{MARK}{closed}" + ("\n" if value[0] in "|>" and value.endswith("\n") else "")


def host_and_port(m: re.Match, between: str, value: str) -> bool:
    """Whether "name:value" is the host and port of an address (http://auth:8080/x), not a name and its secret."""
    return (between == ":" and bool(re.match(r"\d{1,5}(?:[/?#]|$)", value))
            and bool(re.search(r"//[\w.-]*$", m.string[max(0, m.start() - 200):m.start()])))


# "the db password is hunter2": people write it like this in a note. Not "the secret is …": that names a Secret
_SAID = re.compile(r"(?i)\b((?:password|passwd|passphrase|passcode|pwd|pin|token|(?:api|access|private|secret)[ _-]?key|credentials?)"
                   r"(?:[ \t]+(?:for|of|to|on|in|at)[ \t]+(?:the[ \t]+)?[\w./-]+)?[ \t]+(?:is|was|are|=>|->)[ \t]+(?:now[ \t]+|still[ \t]+)?[\"'`]?)"
                   r"([^\s\"'`]{3,})")
# what follows "the password is" when it is not the password
_ORDINARY = frozenset("""the not now still only too also always never set kept held wrong invalid incorrect missing empty read required optional
    different same from per for with under inside via correct okay fine old new weak strong default available unavailable unknown known private
    public secret safe gone lost valid what where whatever wherever base64 there here one any all stale fresh plain bad good
    mandatory unique identical long short up down out off""".split())


def redact_note(text: str) -> tuple[str, int]:
    """For what a person or an agent writes down in sentences: also "the password is …"."""
    from .masking import mask_commands

    text, total = redact_text(text)
    before = text.count(MARK)
    text = mask_commands(text)
    total += text.count(MARK) - before

    def hide(m: re.Match) -> str:
        nonlocal total
        value = m[2].rstrip(".,;:!?)")
        if value.startswith(MARK) or value.lower() in _ORDINARY or re.fullmatch(r"[a-z]+(?:ed|ing|en|ble)|per-[a-z-]+", value):
            return m[0]  # "is rotated", "is stored in the vault"
        total += 1
        return f"{m[1]}{MARK}{m[2][len(value):]}"
    return _SAID.sub(hide, text), total


def redact_text(text: str) -> tuple[str, int]:
    """(redacted text, number of redactions)."""
    total = 0
    for pattern, repl in _PATTERNS:
        text, n = pattern.subn(repl, text) if pattern is not None else repl(text)
        total += n
    return text, total


def redact(value):
    """Deep-redact every string in a JSON-like structure. Returns (value, count)."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        out, total = {}, 0
        for k, v in value.items():
            out[k], n = redact(v)
            total += n
        return out, total
    if isinstance(value, (list, tuple)):
        items, total = [], 0
        for v in value:
            r, n = redact(v)
            items.append(r)
            total += n
        return items, total
    return value, 0
