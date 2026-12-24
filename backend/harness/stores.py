"""Where a company keeps its metrics, the login each place asks for, and which part of it is this cluster.

A Prometheus inside the cluster needs no login. The rest is for every one, as a central one in a cluster is often called just that:

* **Services in the cluster** that speak Prometheus' language under other names and paths: Thanos, VictoriaMetrics, Mimir, Cortex.
* **Managed ones** outside of it: Google's, Amazon's and Azure's take the login of that cloud's own command line, which the
  person already has. Everybody else takes a user and password, a token, or a header that names the tenant.
* **Several clusters in one store.** ``shop/checkout`` exists in staging and in production there, and both would be added up. The
  names of this cluster's machines tell which part is its own, and every question is limited to that part. A store that has
  machines, but none of these, belongs to another cluster: then there is no number rather than a wrong one.

Written after the vendors' documentation of December 2026; the logins were tried against pretend servers only.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import ssl
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Iterable

import httpx

from . import programs

logger = logging.getLogger(__name__)

CLI_SECONDS = 20.0  # a cloud's command line starts slowly, and may have to renew a login


class NoWay(httpx.RequestError):
    """Why this store can't be asked now, and what to do about it. An error of the connection for whoever only wants a number."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(problem)
        self.problem, self.fix = problem, fix


# ── an address, and the login in it ──────────────────────────────────────────

_GIVEN: dict[str, dict] = {}  # logins that were written into an address, by the place they are for; in memory only


def split_login(url: str) -> tuple[str, dict | None]:
    """https://user:password@host as the address, and the login. Everything before the last @ is the login, whatever is in it: a
    password written as it is, with an @ or a / of its own, must not leave a part of itself in what is shown."""
    scheme, sep, rest = url.partition("://") if "://" in url else ("", "", url)
    said, at, address_ = rest.rpartition("@")
    if not at or ":" not in said and "/" in said:
        return url, None
    user, _, password = said.partition(":")
    return f"{scheme}{sep}{address_}", {"user": urllib.parse.unquote(user), "password": urllib.parse.unquote(password)}


def origin(url: str) -> str:
    """Scheme, host and port, always all three: what a login is for."""
    parts = urllib.parse.urlsplit(url if "://" in url else f"//{url}")
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{parts.scheme}://{parts.hostname or ''}:{port or {'http': 80, 'https': 443}.get(parts.scheme, 0)}"


def address(url: str) -> str:
    """The address alone. A login in it stays here, for the place it was written for: nothing that is logged, shown, stored or
    put on a receipt ever gets to see it."""
    clean, login = split_login(url)
    if login:
        _GIVEN[origin(clean)] = login
    return clean


# ── logins ───────────────────────────────────────────────────────────────────

def _cli(cmd: list[str], cloud: str, login: str) -> str:
    """What a cloud's own command line prints. ``login``: what to run when it has no login any more."""
    exe = programs.find(cmd[0])
    if exe is None:
        raise NoWay(f"The metrics are in {cloud}, and its command line ({cmd[0]}) is not installed here.", f"Install it, then run `{login}`.")
    try:
        done = programs.run([exe, *cmd[1:]], CLI_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        raise NoWay(f"{cloud}'s command line did not answer in time.", f"Try `{login}`, then this again.") from None
    if done.returncode != 0 or not (done.stdout or "").strip():
        raise NoWay(f"The metrics are in {cloud}, and you are not logged in there any more.", f"Run `{login}`, then try again.")
    return done.stdout.strip()


def _told(cmd: list[str], cloud: str, login: str, *needs: str) -> dict:
    """The same as JSON, with what is needed in it."""
    said = _cli(cmd, cloud, login)
    try:
        got = json.loads(said)
        if all(got.get(name) for name in needs):
            return got
    except (ValueError, AttributeError):
        pass
    raise NoWay(f"{cloud}'s command line answered without a login in it.", f"Run `{login}`, then try again.")


def google_token() -> tuple[str, float]:
    # it says nothing about how long it is good for: an hour at most, and a refused one is fetched again
    return _cli(["gcloud", "auth", "print-access-token"], "Google Cloud", "gcloud auth login"), time.time() + 1800


def azure_token() -> tuple[str, float]:
    got = _told(["az", "account", "get-access-token", "--resource", "https://prometheus.monitor.azure.com", "-o", "json"],
                "Azure", "az login", "accessToken")
    return got["accessToken"], float(got.get("expires_on") or time.time() + 1800)


@dataclass
class AwsKeys:
    key: str
    secret: str
    session: str = ""
    until: float = 0.0


def aws_profile() -> str:
    """The profile this cluster's own kubeconfig entry logs in with: a company has one for every account. "" for the default, or
    when the environment already says which."""
    from . import kube

    if os.getenv("AWS_PROFILE") or os.getenv("AWS_ACCESS_KEY_ID"):
        return ""
    files = [kube._read(f) for f in (kube._kubeconfig() or "").split(os.pathsep) if f]

    def entry(part: str, name: str | None) -> dict:
        return next((e.get(part) or {} for f in files for e in f.get(part + "s") or [] if isinstance(e, dict) and e.get("name") == name), {})

    login = entry("user", entry("context", kube.current_context()).get("user")).get("exec") or {}
    args = [str(a) for a in login.get("args") or []]
    env = {e.get("name"): str(e.get("value") or "") for e in login.get("env") or [] if isinstance(e, dict)}
    return next((after for arg, after in zip(args, args[1:]) if arg == "--profile"), "") or env.get("AWS_PROFILE", "")


def _aws(cmd: list[str], *needs: str) -> dict:
    which = ["--profile", profile] if (profile := aws_profile()) else []
    return _told(["aws", *cmd, *which], "AWS", " ".join(["aws sso login", *which]), *needs)


def aws_keys() -> AwsKeys:
    got = _aws(["configure", "export-credentials", "--format", "process"], "AccessKeyId", "SecretAccessKey")
    ends = got.get("Expiration")
    until = dt.datetime.fromisoformat(ends.replace("Z", "+00:00")).timestamp() if ends else time.time() + 1800
    return AwsKeys(got["AccessKeyId"], got["SecretAccessKey"], got.get("SessionToken") or "", until)


def _quoted(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.~")


def _spelled_out(url: httpx.URL) -> str:
    """What is asked, in the one spelling AWS signs."""
    return "&".join(f"{k}={v}" for k, v in sorted((_quoted(k), _quoted(v)) for k, v in url.params.multi_items()))


def signed(method: str, url: httpx.URL, keys: AwsKeys, region: str, service: str, body: bytes = b"", now: float | None = None,
           kind: str = "") -> dict[str, str]:
    """The headers of AWS' Signature Version 4 for this request. ``kind``: the content type of its body."""
    at = dt.datetime.fromtimestamp(time.time() if now is None else now, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = {"host": url.netloc.decode(), "x-amz-date": at, **({"content-type": kind} if kind else {}),
               **({"x-amz-security-token": keys.session} if keys.session else {})}
    names = ";".join(sorted(headers))
    path = "/".join(_quoted(_quoted(part)) for part in url.path.split("/")) or "/"
    request = "\n".join([method, path, _spelled_out(url), *(f"{k}:{headers[k]}" for k in sorted(headers)), "", names, hashlib.sha256(body).hexdigest()])
    scope = f"{at[:8]}/{region}/{service}/aws4_request"
    key = f"AWS4{keys.secret}".encode()
    for part in (*scope.split("/"), "\n".join(["AWS4-HMAC-SHA256", at, scope, hashlib.sha256(request.encode()).hexdigest()])):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return {**{k: v for k, v in headers.items() if k != "host"}, "authorization": (
        f"AWS4-HMAC-SHA256 Credential={keys.key}/{scope}, SignedHeaders={names}, Signature={key.hex()}")}


_AMAZON = re.compile(r"aps-workspaces(?:-fips)?\.([a-z0-9-]+)\.amazonaws\.com(\.cn)?")
_GOOGLE = re.compile(r"monitoring\.googleapis\.com|monitoring\.[a-z0-9-]+\.rep\.googleapis\.com")
_AZURE = re.compile(r".+\.prometheus\.monitor\.azure\.(com|cn|us)")
_KEYS: dict[str, Any] = {}  # what a command line handed out, for all stores of that cloud


def _typed(url: str) -> dict:
    """The login somebody typed in `sniffdog connect`, from this machine's keychain: {"user", "password"} or {"token"}."""
    try:
        from sniffdog.connect import login_for
    except ImportError:  # a server without the program
        return {}
    return login_for(url)


def _host(url: str) -> str:
    return (httpx.URL(url).host if url else "") or ""


def name(url: str) -> str:
    """What a person calls it; "" for an address that says nothing."""
    host = _host(url)
    if _GOOGLE.fullmatch(host):
        project = re.search(r"/projects/([^/]+)/", url)
        return f"Google Managed Prometheus{f' (project {project[1]})' if project else ''}"
    if found := _AMAZON.fullmatch(host):
        return f"Amazon Managed Prometheus ({found[1]})"
    if _AZURE.fullmatch(host):
        return f"Azure Monitor ({host.split('.')[0]})"
    return f"Grafana Cloud ({host})" if host.endswith(".grafana.net") else ""


def _still_good(cloud: str, fetch: Callable[[], Any], again: bool) -> Any:
    kept = _KEYS.get(cloud)
    until = getattr(kept, "until", None) or (kept[1] if isinstance(kept, tuple) else 0.0)
    if again or kept is None or until < time.time() + 60:
        kept = _KEYS[cloud] = fetch()
    return kept


def in_the_open(url: str) -> bool:
    """Whether others can read on the way what is sent there: plain http, and not to this machine itself."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "http" or host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _fine_in_the_open(url: str) -> bool:
    try:
        from sniffdog.connect import fine_in_the_open
    except ImportError:  # a server without the program: its address was written by hand
        return True
    return fine_in_the_open(url)


def login_header(url: str) -> str:
    """What somebody gave us for this place, in the environment, in the address or in `sniffdog connect`; "" for nothing."""
    given = _GIVEN.get(origin(url)) or {}
    user = os.getenv("SNIFFDOG_PROMETHEUS_USER") or given.get("user")
    password = os.getenv("SNIFFDOG_PROMETHEUS_PASSWORD") or given.get("password")
    typed = {"user": user, "password": password} if user else _typed(url)
    if typed.get("token"):
        return f"Bearer {typed['token']}"
    if typed.get("user"):
        return "Basic " + base64.b64encode(f"{typed['user']}:{typed.get('password') or ''}".encode()).decode()
    return ""


def log_in(request: httpx.Request, again: bool = False) -> bool:
    """Put on this request what its store asks for. ``again``: what was sent before is not good any more. Whether trying once
    more can help at all."""
    url, host = request.url, request.url.host
    if "authorization" not in request.headers or again:  # what somebody set themselves goes first
        if url.scheme == "https" and (_GOOGLE.fullmatch(host) or _AZURE.fullmatch(host)):
            fetch = google_token if _GOOGLE.fullmatch(host) else azure_token
            request.headers["authorization"] = f"Bearer {_still_good(fetch.__name__, fetch, again)[0]}"
            return True
        if url.scheme == "https" and (found := _AMAZON.fullmatch(host)):
            for old in ("authorization", "x-amz-date", "x-amz-security-token"):
                request.headers.pop(old, None)
            request.url = url = url.copy_with(query=_spelled_out(url).encode())
            request.headers.update(signed(request.method, url, _still_good(f"aws {aws_profile()}", aws_keys, again), found[1], "aps",
                                          request.content, kind=request.headers.get("content-type", "")))
            return True
        if header := login_header(str(url)):
            request.headers["authorization"] = header
    if "authorization" in request.headers and in_the_open(str(url)) and not _fine_in_the_open(str(url)):
        del request.headers["authorization"]
        raise NoWay(f"The login for {origin(str(url))} was not sent: the address is plain http, so others could read it on the way.",
                    "Use its https address, or run `sniffdog connect`, which asks whether that is fine.")
    return False


def right_to_read(url: str) -> str:
    """What a login needs before a managed store shows it anything; "" for any other store."""
    host = _host(url)
    if _GOOGLE.fullmatch(host):
        return "the role roles/monitoring.viewer in that project"
    if _AMAZON.fullmatch(host):
        return "the rights aps:QueryMetrics and aps:GetLabels on that workspace"
    return "the role Monitoring Data Reader on that workspace, also for its owner" if _AZURE.fullmatch(host) else ""


def trusted() -> Any:
    """What to check a store's certificate against: SNIFFDOG_PROMETHEUS_CA besides the public ones, else what this machine trusts,
    a company's own certificate included."""
    if own := os.getenv("SNIFFDOG_PROMETHEUS_CA"):
        context = ssl.create_default_context()
        try:
            context.load_verify_locations(cafile=own)
        except OSError as exc:  # then its certificate is not trusted, and that is what is said
            logger.warning("SNIFFDOG_PROMETHEUS_CA: %s can't be read (%s)", own, type(exc).__name__)
        return context
    if os.getenv("SSL_CERT_FILE") or os.getenv("SSL_CERT_DIR"):
        return True  # httpx reads both
    try:
        import truststore
    except ImportError:
        return True
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def untrusted(exc: BaseException | None) -> bool:
    """Whether a connection failed because of the certificate at the other end."""
    while exc is not None:
        if isinstance(exc, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


# ── one cluster's part of a store with several ───────────────────────────────

_TOKEN = re.compile(r'''\s+|\#[^\n]*|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`|[a-zA-Z_:][a-zA-Z0-9_:]*|\d[\w.]*|.''', re.S)
_LISTS = frozenset(("by", "without", "on", "ignoring", "group_left", "group_right"))  # labels in brackets follow
_SPOKEN = _LISTS | {"and", "or", "unless", "bool", "offset", "atan2", "inf", "nan"}
_SUMS = frozenset(("sum", "avg", "min", "max", "count", "group", "stddev", "stdvar", "topk", "bottomk", "quantile", "count_values", "limitk",
                   "limit_ratio"))


_MATCHER = re.compile(r'''\s*([a-zA-Z_]\w*)\s*(=~|!~|!=|=)\s*("(?:[^"\\]|\\.)*"|[^",{}\s]+)\s*(?:,|$)''')


def matchers_in(said: str) -> list[str]:
    """['cluster="prod"', ...] of what somebody wrote, also when a shell has eaten the quotes."""
    text, at, out = said.strip().strip("{}").strip(), 0, []
    while at < len(text):
        found = _MATCHER.match(text, at)
        if found is None:
            raise NoWay(f"SNIFFDOG_PROMETHEUS_ONLY says {said.strip()[:80]}, which is no label with a value.", "Write it like this: cluster=\"prod\"")
        out.append(f"{found[1]}{found[2]}{found[3] if found[3].startswith(chr(34)) else json.dumps(found[3])}")
        at = found.end()
    return out


def _settled(tokens: list[str]) -> set[str]:
    """The labels that the inside of a selector ties to one value. Anything else about a label (``cluster!=""``, ``cluster=~".*"``) still
    lets other clusters in."""
    said = [t for t in tokens if not t.isspace() and not t.startswith("#")]
    return {label.strip("\"'`") for label, sign, value in zip(said, said[1:], said[2:]) if sign == "=" and value[0] in "\"'`" and len(value) > 2}


def only(query: str, matchers: str) -> str:
    """The same question about one cluster: ``matchers`` (``cluster="prod"``) goes into every selector of the query."""
    if not matchers:
        return query
    tokens, out, i = _TOKEN.findall(query), [], 0

    def after(j: int) -> int:
        while j < len(tokens) and (tokens[j].isspace() or tokens[j].startswith("#")):
            j += 1
        return j

    def until(j: int, end: str) -> int:
        while j < len(tokens) and tokens[j] != end:
            j += 1
        return j

    while i < len(tokens):
        token = tokens[i]
        following = tokens[j] if (j := after(i + 1)) < len(tokens) else ""
        if token == "{":
            end = until(i, "}")
            body = "".join(tokens[i + 1:end])
            settled = _settled(tokens[i + 1:end])
            new = ",".join(m for m in matchers_in(matchers) if re.match(r"\w+", m)[0] not in settled)
            out.append("{" + new + ("," if new and body.strip() else "") + body + "}")
            i = end + 1
            continue
        if token == "[":  # a length of time
            end = until(i, "]")
            out.append("".join(tokens[i:end + 1]))
            i = end + 1
            continue
        word = token.lower()
        if word in _LISTS and following == "(":
            end = until(j, ")")
            out.append("".join(tokens[i:end + 1]))
            i = end + 1
            continue
        out.append(token)
        if re.match(r"[a-zA-Z_:]", token) and word not in _SPOKEN and following not in ("(", "{") and not (
                word in _SUMS and following.lower() in ("by", "without")):
            out.append("{" + matchers + "}")
        i += 1
    return "".join(out)


# How the stores of several clusters tell them apart: by a label somebody chose for the cluster (the last one is Google's second)...
CLUSTER_LABELS = ("cluster", "cluster_name", "clusterName", "clustername", "cluster_id", "clusterID", "clusterArn", "cluster_arn", "k8s_cluster",
                  "k8s_cluster_name", "kube_cluster", "kube_cluster_name", "kubernetes_cluster", "kubernetes_cluster_name", "eks_cluster",
                  "eks_cluster_name", "gke_cluster", "aks_cluster", "source_cluster", "workload_cluster", "managed_cluster", "location")
# ... or by where it runs. Apps have such labels too, so these count only on what the cluster says of its machines
SURROUNDINGS = ("environment", "env", "stage", "region", "datacenter", "dc")
# What says something about machines, and where the machine's name is. Prometheus calls the name in a metric exported_node when the
# machine that was scraped has taken the plain one. cAdvisor does not name its machine: whoever set the scraping up did, or did not.
_KUBE, _CADVISOR = ("exported_node", "node"), ("node", "kubernetes_io_hostname", "kubernetes_node", "instance")
_MACHINES = (("kube_node_info", _KUBE), ("kubelet_node_name", _KUBE), ("machine_memory_bytes", _CADVISOR))
_SEVERAL = "The metrics are from several clusters, and "
_SAY_IT = "Say which part is this cluster with SNIFFDOG_PROMETHEUS_ONLY, for example "


class Machines(list):
    """The names of some of a cluster's machines, and how many it has in all (None: not known)."""

    total: int | None = None


def part_of(ask: Callable[[str], list[dict]], machines: list[str]) -> str:
    """The matchers that pick this cluster's part out of a store, going by the names of its machines; "" when it has this cluster
    only. Raises ``NoWay`` when it is about other clusters, or when that can't be told: then there is no number rather than a wrong one."""
    names, total = [m for m in machines if re.fullmatch(r"[A-Za-z0-9.-]+", m)][:50], getattr(machines, "total", None)
    every: list[dict] = []
    for known, named in _MACHINES:  # one kind of metric at a time: what comes from two places may be labelled in two ways
        labels = CLUSTER_LABELS + (SURROUNDINGS if known == "kube_node_info" else ())
        by = ", ".join(labels)
        if every := ask(f"count by ({by}) (count by ({', '.join(named)}, {by}) ({known}))"):
            break
    if not every:
        return _without_machines(ask)
    others = [r.get("metric") or {} for r in every]
    if not names:
        if len(others) < 2:
            return ""  # there is only one cluster it can be
        raise NoWay(_SEVERAL + "your account may not list this cluster's machines, so Sniffdog can't tell which part is its own.",
                    _SAY_IT + _labels(_most(every)))
    these = f"({'|'.join(n.replace('.', '[.]') for n in names)})(:[0-9]+)?"
    # what was scraped by one of our machines is not about it when it names another one
    where = [f'{known}{{{label}=~"{these}"{",exported_node=" + chr(34) * 2 if named is _KUBE and label == "node" else ""}}}' for label in named]
    ours = [r.get("metric") or {} for r in ask(f"count by ({', '.join(named)}, {by}) ({' or '.join(where)})")]
    if not ours and named is _CADVISOR:
        if len(others) < 2:
            return ""  # one cluster, as far as anybody can tell
        raise NoWay(_SEVERAL + "nothing in them says which one is yours.", _SAY_IT + _labels(_most(every)))
    if not ours:
        raise NoWay("These metrics are from another cluster: none of this cluster's machines are in them.",
                    "Set SNIFFDOG_PROMETHEUS_URL to this cluster's metrics, or run `sniffdog connect`. If they are the right ones after all, "
                    'SNIFFDOG_PROMETHEUS_ONLY="" turns this check off')
    called: dict[str, list[dict]] = {}  # machine -> what the store says about it, once for each cluster that has one of this name
    for m in ours:
        called.setdefault(next((n for n in (m.get(label, "").partition(":")[0] for label in named) if n in names), ""), []).append(m)
    for label in CLUSTER_LABELS:
        if twice := next((v for v in ({m.get(label, "") for m in ms} for ms in called.values()) if len(v) > 1), None):
            shown = " or ".join(f"{label}={json.dumps(v, ensure_ascii=False)}" for v in sorted(twice)[:2])
            raise NoWay(_SEVERAL + "more than one has machines with these names.", f"Say which one is this cluster with SNIFFDOG_PROMETHEUS_ONLY: {shown}")

    def alike(a: dict, b: dict) -> bool:
        return all(a.get(label, "") == b.get(label, "") for label in labels)

    others, chosen = [o for o in others if not any(alike(o, m) for m in ours)], []
    for label in labels:  # as few as are needed: what else is measured here may not have every label
        mine = {m.get(label, "") for m in ours}
        if len(mine) == 1 and any(o.get(label, "") not in mine for o in others):
            value = mine.pop()
            chosen.append(f"{label}={json.dumps(value, ensure_ascii=False)}")
            others = [o for o in others if o.get(label, "") == value]
    label = "exported_node" if any(m.get("exported_node") for m in ours) else "node"
    if others or not chosen and total and named is _KUBE and _far_more(ask, known, label, total):  # under a label nobody here knows
        raise NoWay(_SEVERAL + "nothing in them says which one is yours.", _SAY_IT + (_labels(_most(every)) or 'cluster="prod"'))
    return ",".join(chosen)


def _far_more(ask: Callable[[str], list[dict]], known: str, label: str, total: int) -> bool:
    """Whether a store names far more machines than this cluster has. By their names, each once: one machine may be told of twice, by two
    copies of kube-state-metrics or by two ways of scraping it. Machines also come and go, so a few more are nothing."""
    there = ask(f'count (count by ({label}) ({known}{{{label}!=""}}))')
    return bool(there) and float(there[0]["value"][1]) > total + max(2, total // 4)


def _without_machines(ask: Callable[[str], list[dict]]) -> str:
    """A store that says nothing about machines: then it matters whether it has several clusters at all."""
    rows = ask(f"count by ({', '.join(CLUSTER_LABELS)}) (up)")

    def targets(some: list[dict]) -> float:
        return sum(float((r.get("value") or (0, 0))[1]) for r in some)

    for label in CLUSTER_LABELS:  # an app may have such a label for something else; a cluster's is on most of what there is
        have = [r for r in rows if (r.get("metric") or {}).get(label)]
        if len({r["metric"][label] for r in have}) > 1 and 2 * targets(have) > targets(rows):
            raise NoWay(_SEVERAL + "nothing in them says which one is yours.", _SAY_IT + _labels(_most(rows)))
    return ""


def _most(rows: list[dict]) -> dict:
    return max(rows, key=lambda r: len(r.get("metric") or {}))


def _labels(row: dict) -> str:
    return ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in sorted((row.get("metric") or {}).items()) if v)


def _googles_name(url: str, context: str) -> str:
    """Google names each cluster's part after the cluster, as `gcloud container clusters get-credentials` names the context."""
    parts = context.split("_", 3)
    return f'cluster="{parts[3]}",location="{parts[2]}"' if _GOOGLE.fullmatch(_host(url)) and len(parts) == 4 and parts[0] == "gke" else ""


_PARTS: dict[tuple[str, str], tuple[float, str | NoWay]] = {}


def forget() -> None:
    _PARTS.clear()
    _KEYS.clear()


class Way(httpx.Auth):
    """What every request to a store goes through: the login it asks for, and the limit to this cluster's part of it."""

    requires_request_body = True

    def __init__(self, store: str, machines: Callable[[], list[str]], client: Callable[[], httpx.Client], cluster: str = "",
                 login: bool = True) -> None:
        """``login``: whether it asks for one itself. The way through the API server has the cluster's own, and carries no other."""
        self.key, self.machines, self.client, self.login = (store, cluster), machines, client, login

    def _part(self) -> str:
        if (said := os.getenv("SNIFFDOG_PROMETHEUS_ONLY")) is not None:
            return ",".join(matchers_in(said))
        if named := _googles_name(*self.key):
            return named
        until, known = _PARTS.get(self.key) or (0.0, "")
        if until < time.monotonic():
            try:
                with self.client() as http:
                    known = part_of(lambda q: _rows(http, q), self.machines())
                until = 3600.0
            except NoWay as no:
                known, until = no, 120.0
            except httpx.TimeoutException:
                known, until = NoWay("The metrics did not say in time which clusters they are from.", "Check that they answer, or say which part "
                                     "is this cluster with SNIFFDOG_PROMETHEUS_ONLY, for example cluster=\"prod\""), 30.0
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code not in (400, 408, 413, 422, 429) and code < 500 or '"kind":"Status"' in exc.response.text.replace(" ", ""):
                    # a login it wants, no Prometheus at all, or the API server had no pod to ask: the question itself hears the same, and
                    # that is what is said
                    return ""
                try:
                    said = " ".join(str(exc.response.json()["error"]).split())[:160]
                except (ValueError, KeyError, TypeError):
                    said = ""
                known, until = NoWay(f"The metrics store refuses what Sniffdog asks: {said}" if said else
                                     f"The metrics did not say which clusters they are from (HTTP {code}).",
                                     "Its own log says more. If only the question whose metrics these are is too much for it, say which part is this "
                                     "cluster with SNIFFDOG_PROMETHEUS_ONLY, for example cluster=\"prod\""), 30.0
            except ValueError:
                return ""
            _PARTS[self.key] = (time.monotonic() + until, known)
        if isinstance(known, NoWay):
            raise known
        return known

    def auth_flow(self, request: httpx.Request):
        if part := self._part():
            request = _limited(request, part)
        may_help = log_in(request) if self.login else False
        response = yield request
        if response.status_code == 401 and may_help:
            log_in(request, again=True)
            yield request


def _limited(request: httpx.Request, part: str) -> httpx.Request:
    """The same request about one cluster, wherever its question is: in the address, or in the body of a POST."""
    def one(asked: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [(k, only(v, part) if k in ("query", "match[]") else v) for k, v in asked]

    url = request.url.copy_with(params=one(request.url.params.multi_items())) if request.url.query else request.url
    if request.method != "POST":
        request.url = url
        return request
    body = urllib.parse.urlencode(one(urllib.parse.parse_qsl(request.content.decode(), keep_blank_values=True)))
    headers = {k: v for k, v in request.headers.items() if k != "content-length"}
    return httpx.Request("POST", url, headers=headers, content=body.encode(), extensions=request.extensions)


class Login(httpx.Auth):
    """Only the login."""

    requires_request_body = True

    def auth_flow(self, request: httpx.Request):
        may_help = log_in(request)
        response = yield request
        if response.status_code == 401 and may_help:
            log_in(request, again=True)
            yield request


def _rows(http: httpx.Client, query: str) -> list[dict]:
    got = http.get("/api/v1/query", params={"query": query})
    got.raise_for_status()
    body = got.json()
    return ((body.get("data") or {}).get("result") or []) if body.get("status") == "success" else []


# lists come with the names only: a node's whole text is long, and there may be many pods
NAMES_ONLY = {"Accept": "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"}


def machines(api) -> Machines:
    """This cluster's own; none when this account may not list them."""
    from . import kube

    out = Machines()
    try:
        status, data = kube.request(api() if callable(api) else api or kube.api_client(), "GET", "/api/v1/nodes?limit=50", timeout=4.0,
                                    more_headers=NAMES_ONLY)
        listed = json.loads(data) if status == 200 else {}
        out.extend(n for item in listed.get("items") or [] if (n := (item.get("metadata") or {}).get("name")))
        if out:
            out.total = len(out) + int((listed.get("metadata") or {}).get("remainingItemCount") or 0)
    except Exception as exc:  # noqa: BLE001 - no cluster: then it can't be compared
        logger.info("could not list the machines of this cluster: %s", exc)
    return out


# ── in the cluster, under other names ────────────────────────────────────────

# (what the service or its label is called, the ports it may be on, the path before /api/v1, what a person calls it)
IN_CLUSTER = (
    (re.compile(r"(^|-)vmsingle(-|$)|victoria-metrics-single|^victoria-?metrics$"), ("http", 8429, 8428), "", "VictoriaMetrics"),
    (re.compile(r"(^|-)vmselect(-|$)"), ("http", 8481), "/select/0/prometheus", "VictoriaMetrics"),
    (re.compile(r"(^|-)thanos-(query|querier)(-frontend)?$"), ("http", "http-query", 9090, 10902), "", "Thanos"),
    (re.compile(r"(^|-)mimir-(gateway|nginx|query-frontend)$"), ("http-metrics", "http", 80, 8080), "/prometheus", "Mimir"),
    (re.compile(r"(^|-)cortex-(nginx|query-frontend)$"), ("http-metrics", "http", 80, 8080), "/prometheus", "Cortex"),
)


def others(items: list[dict]) -> list[tuple[str, str, int | str, str, str]]:
    """(namespace, name, port, path, what it is) of the services that speak Prometheus' language under another name, best first."""
    found = []
    for item in items:
        meta, spec = item.get("metadata") or {}, item.get("spec") or {}
        service, labels = meta.get("name") or "", meta.get("labels") or {}
        said = [service, *(str(labels.get(k) or "") for k in ("app.kubernetes.io/name", "app"))]
        for rank, (pattern, ports, path, what) in enumerate(IN_CLUSTER):
            if not any(pattern.search(text) for text in said) or service.endswith(("-headless", "-discovery")):
                continue
            offered = spec.get("ports") or []
            port = next((p["port"] for want in ports for p in offered if want in (p.get("name"), p.get("port"))), None)
            if port is not None:
                found.append((rank, spec.get("clusterIP") in (None, "", "None"), meta.get("namespace") or "", service, port, path, what))
            break
    return [entry[2:] for entry in sorted(found, key=lambda e: e[:4])]


def openshift(api) -> tuple[str, dict[str, str]] | None:
    """(address, headers) of OpenShift's own metrics, for the login somebody already has there; None on any other Kubernetes."""
    from . import kube

    try:
        route = kube.get_json(api, "/apis/route.openshift.io/v1/namespaces/openshift-monitoring/routes/thanos-querier", 4.0)
    except Exception:  # noqa: BLE001 - not OpenShift, or not for this account
        return None
    host = (route.get("spec") or {}).get("host")
    headers: dict[str, str] = {}
    try:
        api.update_params_for_auth(headers, [], ["BearerToken"])
    except Exception:  # noqa: BLE001
        return None
    token = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    return (f"https://{host}", {"Authorization": token}) if host and token else None


# ── in the cloud, for `sniffdog connect` ─────────────────────────────────────

@dataclass(frozen=True)
class CloudStore:
    label: str
    url: str


def google_store(context: str) -> list[CloudStore]:
    """A GKE cluster's metrics are kept in its project. The project is in the name of the context."""
    parts = context.split("_")
    if len(parts) < 4 or parts[0] != "gke":
        return []
    url = f"https://monitoring.googleapis.com/v1/projects/{parts[1]}/location/global/prometheus"
    return [CloudStore(name(url), url)]


def amazon_stores(server: str) -> list[CloudStore]:
    region = re.search(r"\.([a-z]{2}(?:-[a-z]+)+-\d)\.eks\.amazonaws\.com", server)
    if not region:
        return []
    got = _aws(["amp", "list-workspaces", "--region", region[1], "--output", "json"])
    return [CloudStore(f"Amazon Managed Prometheus {w.get('alias') or w['workspaceId']} ({region[1]})",
                       f"https://aps-workspaces.{region[1]}.amazonaws.com/workspaces/{w['workspaceId']}")
            for w in got.get("workspaces") or [] if (w.get("status") or {}).get("statusCode") in (None, "ACTIVE")]


def azure_stores(server: str) -> list[CloudStore]:
    if not re.search(r"\.azmk8s\.(io|cn|us)", server):
        return []
    got = json.loads(_cli(["az", "monitor", "account", "list", "-o", "json"], "Azure", "az login"))
    found = [(w.get("name"), (w.get("metrics") or (w.get("properties") or {}).get("metrics") or {}).get("prometheusQueryEndpoint")) for w in got or []]
    return [CloudStore(f"Azure Monitor {label}", url) for label, url in found if url]


def in_the_cloud(context: str, server: str) -> list[CloudStore]:
    """The managed stores this cluster's metrics may be in, as far as the cloud's own command line can say."""
    out: list[CloudStore] = []
    for look in (lambda: google_store(context), lambda: amazon_stores(server), lambda: azure_stores(server)):
        try:
            out += look()
        except (NoWay, ValueError, KeyError) as exc:
            logger.info("could not list a cloud's metrics stores: %s", exc)
    return out
