"""One way into the cluster, and plain words when it is closed.

Everything that talks to Kubernetes takes its client from here: the current kubeconfig context
(or ``SNIFFDOG_KUBE_CONTEXT``), and the pod's own service account when Sniffdog runs inside a
cluster. Calls never retry and always time out, so an unreachable cluster costs seconds.

``cluster_status`` answers the first question of any session, "am I connected, and to what?", and
``explain`` turns the client's exceptions into one sentence about what is wrong and one about what
to do, because "ConfigException: Invalid kube-config file" helps nobody at 3am.
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import io
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass

from . import login


def _kubeconfig() -> str | None:
    """$KUBECONFIG as it is now, else the default file. The client library decides both only once, when it is imported."""
    return os.getenv("KUBECONFIG") or default_file()


def default_file() -> str:
    return os.path.join(os.path.expanduser("~"), ".kube", "config")


def _read(path: str) -> dict:
    import yaml

    try:
        data = _parsed(os.path.expanduser(path))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


_PARSED: dict[str, tuple[tuple, object]] = {}


def _parsed(path: str):
    """One kubeconfig file as data, read again only when it has changed. With 200 clusters in it that takes over a second in
    plain Python, and one look asks for it dozens of times."""
    import yaml

    seen = os.stat(path)
    stamp = (seen.st_mtime_ns, seen.st_size)
    if (hit := _PARSED.get(path)) and hit[0] == stamp:
        return hit[1]
    now = time.time()
    data = yaml.load(_text(path), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    if abs(now - seen.st_mtime) > 2:  # one that was written this very moment may be written again without looking any different
        _PARSED[path] = (stamp, data)
    return data


class _Text(io.StringIO):
    """The text of a file that still knows the file's name, so that a YAML error can say where it is."""


def _text(path: str, mode: str = "r", **kw):
    """A kubeconfig as kubectl reads it: UTF-8 or UTF-16, with or without a byte order mark. The client library reads it in the
    machine's own encoding. On Windows that spoils every name with an accent, and what PowerShell wrote can't be read at all."""
    if mode != "r":
        return open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"}), **kw)
    with open(path, "rb") as fh:
        raw = fh.read()
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    text = _Text(raw.decode(encoding, "replace"))
    text.name = path
    return text


class _Yaml:
    """What the client library's kubeconfig reader uses of the yaml module."""

    @staticmethod
    def safe_load(stream):
        import copy

        import yaml

        # a copy: the library writes a renewed token into what it has read
        return copy.deepcopy(_parsed(stream.name)) if isinstance(stream, _Text) else yaml.safe_load(stream)

    @staticmethod
    def safe_dump(*args, **kw):
        import yaml

        return yaml.safe_dump(*args, **kw)


def _config():
    """The client library's kubeconfig reader, taught to read files as kubectl does and to run login helpers with care."""
    from kubernetes import config
    from kubernetes.config import kube_config

    kube_config.open, kube_config.yaml = _text, _Yaml
    login.install()
    return config


def contexts_in(path: str) -> list[str]:
    """The names of the contexts in one kubeconfig file; empty when it can't be read."""
    return [str(c.get("name")) for c in _read(path).get("contexts") or [] if isinstance(c, dict)]


def current_in(files: list[str]) -> str:
    """The current context of these kubeconfig files together: the first one that names any, as kubectl reads them."""
    return next((str(c) for f in files if f and (c := _read(f).get("current-context"))), "")


@contextlib.contextmanager
def env_on(context: str):
    """The environment in which kubectl, Helm or a script that calls them works on this context.

    They read KUBECONFIG and nothing of ours, so a small file that only names the current context is put in front of it: the
    first file that names one wins. A --context in the command itself still beats it."""
    env = dict(os.environ)
    if context and "HELM_KUBECONTEXT" in env:
        env["HELM_KUBECONTEXT"] = context  # Helm puts its own variable before any file
    files = (_kubeconfig() or "").split(os.pathsep)
    if not context or current_in(files) == context or not any(context in contexts_in(f) for f in files):
        yield env
        return
    fd, path = tempfile.mkstemp(prefix="sniffdog-", suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"apiVersion: v1\nkind: Config\ncurrent-context: {json.dumps(context, ensure_ascii=False)}\n")
        yield {**env, "KUBECONFIG": os.pathsep.join([path, *files])}
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


@dataclass(frozen=True)
class ClusterStatus:
    ok: bool
    context: str = ""
    server: str = ""
    version: str = ""
    problem: str = ""  # what is wrong, in one sentence
    fix: str = ""  # what to do about it, in one sentence


def current_context(context: str | None = None) -> str:
    """The name of the kubeconfig context in use; empty when there is no kubeconfig."""
    wanted = context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or ""
    if wanted:
        return wanted
    try:
        _, active = _config().list_kube_config_contexts(config_file=_kubeconfig())
        return (active or {}).get("name", "")
    except Exception:  # noqa: BLE001 - a missing or broken kubeconfig is reported by whoever connects
        return ""


def file_context(path: str) -> str:
    """The current context written in one kubeconfig file, whatever the environment says; empty when it can't be read."""
    try:
        _, active = _config().list_kube_config_contexts(config_file=path)
        return (active or {}).get("name", "")
    except Exception:  # noqa: BLE001
        return ""


CONNECT_SECONDS = 4.0  # a server behind a VPN that is off never answers at all: no need to wait as long as for a slow answer


def seconds(timeout):
    """A timeout in the form the client honours: it silently ignores a float, but not a (connect, read) pair."""
    return (min(timeout, CONNECT_SECONDS), timeout) if isinstance(timeout, (int, float)) else timeout


TRIES = 5  # how often a request is sent that the API server is too busy to look at


def _busy(status, headers) -> bool:
    """Whether the server put this request off (429: it has not looked at it). Waits as long as it asks, 5 seconds at most."""
    if status != 429:
        return False
    try:
        wait = float((headers or {}).get("Retry-After") or 1)
    except (TypeError, ValueError):  # a date instead of seconds
        wait = 1.0
    time.sleep(min(max(wait, 0.1), 5.0))
    return True


def as_sent(response, kind=None, *_):
    """What the API server answered, as plain data. Left to itself, the client library makes an object of its own out of every
    part of an answer. For 5,000 pods that takes 13 seconds instead of a quarter of one, and a single empty field (a Service
    without endpoints has "endpoints": null) makes it refuse the whole list. Log text stays text, also when it is JSON."""
    data = getattr(response, "data", response)
    if isinstance(data, bytes):
        data = data.decode("utf-8", "replace")
    if kind == "str":
        return data
    try:
        return json.loads(data)
    except ValueError:
        return data


FIELD_MANAGER = "sniffdog"


def signed(args: tuple) -> tuple:
    """The arguments of the client's ``call_api``, naming Sniffdog as the author of a change: its fields are then its own
    in the object's history (``kubectl get --show-managed-fields``). A trial run of something new is signed as well. For
    both shapes the client library has had."""
    changes = ("PATCH", "PUT")
    if len(args) > 3 and (args[1] in changes or args[1] == "POST" and ("dryRun", "All") in (args[3] or [])):
        # (path, method, path_params, query_params, ...)
        if not any(k == "fieldManager" for k, _ in args[3] or []):
            return (*args[:3], [*(args[3] or []), ("fieldManager", FIELD_MANAGER)], *args[4:])
    elif len(args) > 1 and (args[0] in changes or args[0] == "POST" and "dryRun=All" in str(args[1])) \
            and "fieldManager=" not in str(args[1]):  # (method, url, ...)
        return (args[0], f"{args[1]}{'&' if '?' in args[1] else '?'}fieldManager={FIELD_MANAGER}", *args[2:])
    return args


def packed(args: tuple) -> tuple:
    """The same arguments, asking for a compressed answer as kubectl does: a list of 5,000 pods is 40 MB, and a tenth of that on
    its way. Never for a live stream: the client library reads one as it comes, and where a gateway in front of the API
    compresses it, every event would be dropped as unreadable."""
    if len(args) > 4 and str(args[0]).startswith("/"):  # (path, method, path_params, query_params, header_params, ...)
        at, live = 4, any(k == "watch" and v for k, v in args[3] or [])
    elif len(args) > 2 and "://" in str(args[1]):  # (method, url, header_params, ...)
        at, live = 2, "watch=true" in str(args[1]).lower()
    else:
        return args
    return (*args[:at], {**(args[at] or {}), "Accept-Encoding": "identity" if live else "gzip"}, *args[at + 1:])


def outside_the_proxy(host: str, port: int | None = None, listed: str | None = None) -> bool:
    """Whether a proxy is left out for this host, by the rules of kubectl and curl: always for this machine, and for what
    NO_PROXY names (a host, a domain with everything under it, an address, a network such as 10.0.0.0/8, or *)."""
    import ipaddress
    from urllib.request import getproxies_environment

    host = host.strip("[]").rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if host == "localhost" or host.endswith(".localhost") or (address and address.is_loopback):
        return True
    listed = getproxies_environment().get("no", "") if listed is None else listed
    for entry in (e.strip().lower() for e in listed.split(",")):
        name, _, only = entry.rpartition(":") if re.search(r"^[^:]+:\d+$", entry) else (entry, "", "")
        if not entry or (only and int(only) != port):
            continue
        if entry == "*":
            return True
        try:
            network = ipaddress.ip_network(name.strip("[]"), strict=False)
        except ValueError:
            domain = name.lstrip("*").lstrip(".")
            if host == domain or host.endswith("." + domain):
                return True
        else:
            if address and address in network:
                return True
    return False


def _proxy(server: str, config_file: str | None, context: str | None) -> str | None:
    """The proxy kubectl takes to this server: the kubeconfig's ``proxy-url``, else the environment's. The client library reads
    NO_PROXY and then forgets it, or takes the proxy of Windows' own settings, depending on its release."""
    from urllib.parse import urlsplit
    from urllib.request import getproxies_environment

    files = (config_file or _kubeconfig() or default_file()).split(os.pathsep)
    wanted = context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or current_in(files)
    entries = {kind: {e.get("name"): e.get(kind[:-1]) or {} for f in reversed(files) if f for e in _read(f).get(kind) or []
                      if isinstance(e, dict)} for kind in ("contexts", "clusters")}
    cluster = entries["clusters"].get((entries["contexts"].get(wanted) or {}).get("cluster")) or {}
    if own := cluster.get("proxy-url"):
        return own
    url = urlsplit(server)
    if outside_the_proxy(url.hostname or "", url.port):
        return None
    return getproxies_environment().get(url.scheme) or None


def _nobody(context: str | None, config_file: str | None) -> str:
    """The user that a context names and that its kubeconfig doesn't have; "" when all is well."""
    files = [f for f in (config_file or _kubeconfig() or "").split(os.pathsep) if f]
    name = context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or current_in(files)
    named = {k: [c for f in files for c in _read(f).get(k) or [] if isinstance(c, dict)] for k in ("contexts", "users")}
    user = next(((c.get("context") or {}).get("user") for c in named["contexts"] if str(c.get("name")) == name), None)
    return str(user) if user and str(user) not in {str(u.get("name")) for u in named["users"]} else ""


def api_client(context: str | None = None, timeout: float | None = None, config_file: str | None = None):
    """A Kubernetes ``ApiClient``: the kubeconfig context, or the service account inside a cluster.
    ``config_file`` reads another kubeconfig (`sniffdog connect` checks every one on the machine)."""
    from kubernetes import client


    config, cfg = _config(), client.Configuration()
    try:
        config.load_kube_config(config_file=config_file or _kubeconfig(),
                                context=context or os.getenv("SNIFFDOG_KUBE_CONTEXT") or None,
                                client_configuration=cfg)
    except login.Refused as refused:
        raise refused.problem from None
    except (config.ConfigException, AttributeError, TypeError, KeyError) as exc:  # the last three: a file of something else
        if not os.getenv("KUBERNETES_SERVICE_HOST"):
            raise config.ConfigException(str(exc)) from exc
        config.load_incluster_config(client_configuration=cfg)
    else:
        if not (cfg.api_key or cfg.cert_file or cfg.username) and (eve := _nobody(context, config_file)):
            raise config.ConfigException(f"the user {eve} is not in the kubeconfig")  # the library would ask as nobody, and be refused
    if renew := getattr(cfg, "refresh_api_key_hook", None):
        def renew_or_say(c):
            try:
                return renew(c)
            except login.Refused as refused:
                raise refused.problem from None

        cfg.refresh_api_key_hook = renew_or_say
    cfg.retries = 0  # an unreachable cluster should fail in seconds, not minutes of retries
    cfg.proxy, cfg.no_proxy = _proxy(cfg.host, config_file, context), ""
    try:
        api = client.ApiClient(cfg)
    except Exception as exc:
        if str(cfg.proxy or "").startswith("socks"):
            raise CannotSee(f"The way to this cluster goes through a SOCKS proxy ({cfg.proxy}), which Sniffdog can't use yet.",
                            "Use an http:// proxy for it, or forward its port (`ssh -L 6443:<server>:6443 <bastion>`) and point the "
                            "kubeconfig's server at https://127.0.0.1:6443.") from exc
        raise
    limit = timeout if timeout is not None else float(os.getenv("SNIFFDOG_KUBE_TIMEOUT", "10"))
    call = api.call_api

    def call_with_timeout(*args, **kw):
        # the generated methods always pass _request_timeout (None when the caller gave none)
        kw["_request_timeout"] = seconds(kw.get("_request_timeout") or limit)
        log = str(args[0]).endswith("/log") and kw.get("_preload_content") is not False
        if log:  # as text: programs log odd bytes
            kw["_preload_content"] = False
        for left in range(TRIES - 1, -1, -1):
            try:
                answer = call(*packed(signed(args)), **kw)
            except Exception as exc:
                if left and _busy(getattr(exc, "status", None), getattr(exc, "headers", None)):
                    continue
                if getattr(exc, "status", None) == 401:
                    login.forget()
                raise
            if not (left and _busy(getattr(answer, "status", None), getattr(answer, "headers", None))):
                if getattr(answer, "status", None) == 401:  # newer releases of the library raise that later, where nobody forgets the login
                    login.forget()
                return as_sent(answer, "str") if log else answer

    api.call_api = call_with_timeout
    api.deserialize = as_sent
    if read := getattr(api, "response_deserialize", None):  # newer releases of the library take the text of an answer here
        def tolerant(response_data, *args, **kw):
            if isinstance(response_data.data, bytes):
                response_data.data = response_data.data.decode("utf-8", "replace").encode()
            return read(response_data, *args, **kw)

        api.response_deserialize = tolerant
    api.sniffdog_timeout = limit  # plain requests (below) use the same limit
    return api


class ApiError(Exception):
    """The API server answered, with an error status."""

    def __init__(self, status: int, reason: str = "", body: bytes = b"") -> None:
        super().__init__(f"({status}) {reason}".strip())
        self.status, self.reason, self.body = status, reason, body


def as_go_writes(value) -> bytes:
    """JSON byte for byte the way the API server writes it. Where a JSON patch tests a value, the server compares the
    bytes it was sent with its own, and Go spells these characters out inside strings."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for char in "&<>\u2028\u2029":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text.encode()


def for_kubectl(value) -> str:
    """JSON as a file for kubectl. It reads a patch that is a list as YAML, which knows no surrogate pairs (json.dumps writes an
    emoji as one) and takes a raw U+2028 for a line break: so what is beyond the 16-bit characters stands as it is, and every
    other one outside ASCII is spelled out."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return "".join(c if ord(c) < 127 or ord(c) > 0xFFFF else f"\\u{ord(c):04x}" for c in text)


def request(api, method: str, path: str, *, params: list | None = None, body: dict | list | bytes | None = None,
            timeout: float | None = None, headers_to: dict | None = None,
            content_type: str = "application/json", more_headers: dict | None = None) -> tuple[int, bytes]:
    """One plain HTTP call to the API server: (status, body). Network failures raise as they are.
    ``headers_to`` is filled with the answer's headers, names in lower case. ``more_headers`` are sent along (to a service
    behind the API server: it passes them on).

    It uses the client's own connection pool (certificates, proxy) and its own credentials, but not its
    ``call_api``, whose signature differs between releases of the client library."""
    from urllib.parse import urlencode

    import urllib3

    cfg = api.configuration
    headers = {"Accept": "application/json", "Accept-Encoding": "gzip", **(more_headers or {})}
    for setting in (cfg.auth_settings() or {}).values():  # the bearer token, refreshed by the client when it expires
        if setting.get("in") == "header" and setting.get("value"):
            headers[setting["key"]] = setting["value"]
    url = cfg.host.rstrip("/") + path + (("?" + urlencode(params)) if params else "")
    extra = {}
    if body is not None:
        headers["Content-Type"] = content_type
        extra["body"] = body if isinstance(body, bytes) else json.dumps(body)
    limit = float(timeout if timeout is not None else
                  getattr(api, "sniffdog_timeout", None) or os.getenv("SNIFFDOG_KUBE_TIMEOUT", "10"))
    for left in range(TRIES - 1, -1, -1):
        response = api.rest_client.pool_manager.request(method, url, headers=headers, retries=False, **extra,
                                                        timeout=urllib3.Timeout(connect=min(limit, CONNECT_SECONDS), read=limit))
        if not (left and _busy(response.status, response.headers)):
            break
    if response.status == 401:
        login.forget()
    if headers_to is not None:
        headers_to.update({k.lower(): v for k, v in response.headers.items()})
    return response.status, response.data


def server_time(api, timeout: float | None = None) -> float | None:
    """The API server's clock, from the Date of an answer. None when it can't be had."""
    from email.utils import parsedate_to_datetime

    try:
        headers: dict = {}
        request(api, "GET", "/version", timeout=timeout, headers_to=headers)
        return parsedate_to_datetime(headers["date"]).timestamp()
    except Exception:  # noqa: BLE001 - only a better clock: whoever asks does without
        return None


def get_json(api, path: str, timeout: float | None = None, params: list | None = None) -> dict:
    """GET a path on the API server and return its JSON; an error status raises ``ApiError``."""
    status, data = request(api, "GET", path, params=params, timeout=timeout)
    if not 200 <= status <= 299:
        raise ApiError(status, _reason(data), data)
    return json.loads(data)


def _reason(data: bytes) -> str:
    try:
        return str(json.loads(data).get("message") or "")[:200]
    except (ValueError, AttributeError):
        return ""


def api_error(status: int, reason: str = "") -> ApiError:
    """An API error as ``get_json`` raises it (for tests and callers that need to build one)."""
    return ApiError(status, reason)


class CannotSee(Exception):
    """The cluster answers, but not to this account: what it may not read, and what to do."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(f"{problem} {fix}")
        self.problem, self.fix = problem, fix


def explain(exc: BaseException, context: str = "", server: str = "") -> tuple[str, str]:
    """(what is wrong, what to do) for a failure talking to the cluster."""
    where = f" (context {context})" if context else ""
    name, text = type(exc).__name__, str(exc)
    status = getattr(exc, "status", None)
    if name in ("LoginProblem", "CannotSee"):
        return exc.problem, exc.fix
    if name == "ConfigException" or getattr(exc, "problem_mark", None) is not None or (
            isinstance(exc, OSError) and exc.filename and str(exc.filename) in map(os.path.expanduser, (_kubeconfig() or "").split(os.pathsep))):
        return _kubeconfig_problem(exc, context)
    if status == 401:
        return (f"The cluster rejected your credentials{where}.",
                "Log in again (for example `aws sso login`, `gcloud auth login` or `az login`), then check "
                "with `kubectl get nodes`.")
    if status == 403:
        return (f"Your account doesn't have permission for that{where}.",
                "Ask for read access to pods, deployments and events in the namespaces you work in "
                "(`kubectl auth can-i list pods`).")
    if status == 404:
        return ("The cluster has nothing by that name.", "Check the name and the namespace.")
    if status:
        return (f"The cluster answered with an error{where}: {status} {getattr(exc, 'reason', '') or ''}".rstrip() + ".",
                "Check with `kubectl get nodes`; if that works, try again.")
    target = f" at {server}" if server else ""
    if "certificate" in text.lower() or "ssl" in name.lower():
        return (f"The cluster's certificate could not be verified{where}.",
                "Refresh the kubeconfig for this cluster, then check with `kubectl get nodes`.")
    if name in ("FileNotFoundError", "ExecProviderError") or "executable" in text:
        return (f"The kubeconfig's login helper could not run{where}: {text.splitlines()[0][:160]}",
                "Install the cloud CLI this kubeconfig uses, or log in again, then check with `kubectl get nodes`.")
    if name in _NETWORK or isinstance(exc, OSError):
        return (f"Can't reach the cluster{target}{where}.",
                "Check your VPN and that the cluster is running: `kubectl get nodes` should answer.")
    first = text.splitlines()[0][:160] if text else name
    return (f"Talking to the cluster failed{where}: {first}", "Check with `kubectl get nodes`; if that works, try again.")


def _few(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _kubeconfig_problem(exc: BaseException, context: str) -> tuple[str, str]:
    """What is wrong with the kubeconfig, from the files themselves: the client library calls most of it "invalid"."""
    import yaml

    connect = "Run `sniffdog connect` to choose a cluster (it checks which ones answer)"
    files = [f for f in (_kubeconfig() or "").split(os.pathsep) if f]
    there = [f for f in files if os.path.isfile(os.path.expanduser(f))]
    if folder := next((f for f in files if not there and os.path.isdir(os.path.expanduser(f))), ""):
        return (f"The kubeconfig {folder} is a folder, not a file.", f"Point KUBECONFIG at the file in it. {connect}.")
    if not there:
        if os.getenv("KUBECONFIG"):
            return (f"No kubeconfig found at {files[0]}, so no cluster is connected.",
                    "It may have been moved or deleted. Run `sniffdog connect` to choose a cluster again, or correct KUBECONFIG if "
                    "you set it yourself (`kubectl get nodes` should then list its nodes).")
        return ("No kubeconfig found, so no cluster is connected.",
                "Run `sniffdog connect` to find the clusters this machine can reach (kubeconfigs, k3s, EKS, GKE, "
                "AKS), or connect kubectl yourself (`kubectl get nodes` should then list its nodes).")
    for f in there:
        try:
            data = _parsed(os.path.expanduser(f))
        except yaml.YAMLError as broken:
            mark = getattr(broken, "problem_mark", None)
            return (f"The kubeconfig {f} is not valid YAML{f' (line {mark.line + 1})' if mark else ''}.",
                    f"Correct that line, or get a new kubeconfig for this cluster. {connect}.")
        except OSError as unread:
            return (f"The kubeconfig {f} could not be read ({unread.strerror or type(unread).__name__}).",
                    "Check its permissions, then run this again.")
        if data is None:
            return (f"The kubeconfig {f} is empty.", f"Get a kubeconfig for your cluster, or point KUBECONFIG at another file. {connect}.")
        if not isinstance(data, dict):
            return (f"{f} is not a kubeconfig.", f"Point KUBECONFIG at your kubeconfig. {connect}.")
    names = list(dict.fromkeys(n for f in there for n in contexts_in(f)))
    wanted = context or current_in(there)
    clusters, users = (list(dict.fromkeys(str(c.get("name")) for f in there for c in _read(f).get(k) or [] if isinstance(c, dict)))
                       for k in ("clusters", "users"))
    if not names and clusters:
        return (f"The kubeconfig has {_few(clusters)}, but no context: that is what says which account goes with which cluster.",
                f"Make one with `kubectl config set-context <name> --cluster={clusters[0]} --user=<user>`.")
    if not names:
        return ("The kubeconfig lists no cluster.", f"Get a kubeconfig for your cluster. {connect}.")
    listed = _few(names)
    if not wanted:
        return ("The kubeconfig has no current context, so it is open which cluster you mean.",
                f"{connect}, or `kubectl config use-context <name>`. It has: {listed}.")
    if wanted not in names:
        return (f"The kubeconfig has no context called {wanted}.", f"{connect}. It has: {listed}.")
    its = next((c.get("context") or {} for f in there for c in _read(f).get("contexts") or [] if isinstance(c, dict) and str(c.get("name")) == wanted), {})
    for what, has in (("cluster", clusters), ("user", users)):
        if its.get(what) and str(its[what]) not in has:
            return (f"The context {wanted} names the {what} {its[what]}, and the kubeconfig has no such {what}.",
                    (f"It has: {_few(has)}. " if has else "") + f"Correct the entry, or get a new kubeconfig for this cluster. {connect}.")
    first = (str(exc).splitlines() or [""])[0][:160].rstrip(". ")
    return (f"The kubeconfig entry for {wanted} can't be used: {first}.", "Check that `kubectl get nodes` works in this terminal.")


_NETWORK = ("MaxRetryError", "NewConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ProtocolError",
            "TimeoutError", "ConnectionError", "ConnectionRefusedError", "gaierror", "ConnectError", "SSLError",
            "NameResolutionError", "ProxyError", "HTTPError")


def is_connection_problem(exc: BaseException) -> bool:
    """True when retrying a different call would fail the same way: no kubeconfig, unreachable, not logged in."""
    name = type(exc).__name__
    return (name in ("ConfigException", "ExecProviderError", "LoginProblem", *_NETWORK) or getattr(exc, "status", None) == 401
            or (isinstance(exc, OSError) and getattr(exc, "status", None) is None and exc.filename is None))  # a file: no network


_RECENT: dict[tuple, tuple[float, ClusterStatus]] = {}
REMEMBER_DOWN_SECONDS = 15.0


def cluster_status(context: str | None = None, timeout: float = 4.0, fresh: bool = True) -> ClusterStatus:
    """Is a cluster connected? One quick call; never raises.

    ``fresh=False`` reuses a failure seen in the last few seconds, so a session with no cluster does not wait
    for the same timeout before every command. A working cluster is always asked again."""
    name, server = current_context(context), ""
    key = (_kubeconfig() or "", name)
    hit = _RECENT.get(key)
    if not fresh and hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        api = api_client(context, timeout=timeout)
        server = api.configuration.host
        version = str(get_json(api, "/version").get("gitVersion") or "")
        _RECENT.pop(key, None)
        return ClusterStatus(True, context=name or "in-cluster", server=server, version=version)
    except Exception as exc:  # noqa: BLE001 - every failure becomes a sentence
        problem, fix = explain(exc, context=name, server=server)
        status = ClusterStatus(False, context=name, server=server, problem=problem, fix=fix)
        _RECENT[key] = (time.monotonic() + REMEMBER_DOWN_SECONDS, status)
        return status


def knock(api) -> None:
    """One small question before many are asked at once: raises when the cluster can't be reached."""
    if hasattr(api, "configuration"):  # not in tests that bring their own clients
        get_json(api, "/version")


def note_down(exc: BaseException, context: str = "") -> tuple[str, str]:
    """``explain``, remembered for a few seconds: what asks next in this process need not wait for the same silence again."""
    problem, fix = explain(exc, context=context)
    _RECENT[(_kubeconfig() or "", context)] = (time.monotonic() + REMEMBER_DOWN_SECONDS, ClusterStatus(
        False, context=context, problem=problem, fix=fix))
    return problem, fix


def note_up() -> None:
    """The cluster has just answered: an earlier silence is over, for everything that comes next in this process."""
    _RECENT.clear()


def recently_down(context: str) -> "ClusterStatus | None":
    hit = _RECENT.get((_kubeconfig() or "", context))
    return hit[1] if hit and hit[0] > time.monotonic() else None


def can_i(api, verb: str, resource: str, group: str = "", namespace: str = "") -> bool | None:
    """Whether this identity may do something; ``None`` when the cluster would not say. ``resource``: "pods", "pods/log"..."""
    resource, _, part = resource.partition("/")
    attributes = {"verb": verb, "resource": resource, "group": group, **({"subresource": part} if part else {}),
                  **({"namespace": namespace} if namespace else {})}
    try:
        status, data = request(api, "POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", timeout=6, body={
            "apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attributes}})
        if not 200 <= status <= 299:
            return None
        return bool((json.loads(data).get("status") or {}).get("allowed"))
    except Exception:  # noqa: BLE001
        return None


# ── which cluster this is, for team records ──────────────────────────────────

_CLUSTER_IDS: dict[str, str] = {}


def cluster_id(context: str | None = None, timeout: float = 4.0) -> str:
    """A stable id for the cluster a context points at, the same for everyone who uses that cluster: the first 16
    hex characters of the SHA-256 of the cluster's CA certificate, which every kubeconfig for the cluster carries
    (whatever the user may read, and whichever address reaches it). Without a CA (an insecure kubeconfig), the
    ``kube-system`` namespace's uid; failing that, the API server's address. A rebuilt cluster gets a new id.
    Empty when there is no cluster at all."""
    key = f"{_kubeconfig() or ''}|{current_context(context)}"
    if key in _CLUSTER_IDS:
        return _CLUSTER_IDS[key]
    try:
        api = api_client(context, timeout=timeout)
    except Exception:  # noqa: BLE001 - no kubeconfig: no cluster to name
        return ""
    basis = ""
    ca = getattr(api.configuration, "ssl_ca_cert", None)
    if ca:
        try:
            with open(ca, "rb") as fh:
                basis = "ca:" + hashlib.sha256(fh.read().strip()).hexdigest()
        except OSError:
            basis = ""
    if not basis:
        try:
            uid = str((get_json(api, "/api/v1/namespaces/kube-system", timeout=timeout).get("metadata") or {})
                      .get("uid") or "")
        except Exception:  # noqa: BLE001 - no permission or no answer: fall back to the address
            uid = ""
        basis = uid or f"server:{api.configuration.host}"
    _CLUSTER_IDS[key] = hashlib.sha256(basis.encode()).hexdigest()[:16]
    return _CLUSTER_IDS[key]


def cluster_mark(context: str | None = None) -> str:
    """What tells this cluster from another of the same name, from the kubeconfig alone: "ca:..." from its certificate
    authority, else "at:..." from its address. Never a request: a slow cluster must not look like another one."""
    try:
        cfg = api_client(context).configuration
    except Exception:  # noqa: BLE001 - no kubeconfig: nothing to tell apart
        return ""
    try:
        with open(cfg.ssl_ca_cert, "rb") as fh:
            return "ca:" + hashlib.sha256(fh.read().strip()).hexdigest()[:16]
    except (OSError, TypeError):
        return "at:" + hashlib.sha256((cfg.host or "").rstrip("/").lower().encode()).hexdigest()[:16]


def cluster_label(context: str | None = None) -> str:
    """How a person names the cluster: the kubeconfig context, or ``in-cluster``."""
    return current_context(context) or "in-cluster"
