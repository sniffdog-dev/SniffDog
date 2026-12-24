"""`sniffdog connect`: find what this machine can reach and connect it, so nothing has to be configured by hand.

    sniffdog connect           # look everywhere, show what was found, connect what you pick (arrow keys)
    sniffdog connect --yes     # connect the recommended choices without asking
    sniffdog connect --json    # what was found, as data

What it looks for, all at once and each with a short time limit:

  clusters  every context in every kubeconfig here: $KUBECONFIG, ~/.kube/config, other files in ~/.kube, k3s,
            Rancher Desktop. Each one is asked for its version, so you see which answer. Clusters in your cloud
            accounts (EKS, GKE, AKS) when that cloud's CLI is installed and logged in: connecting one runs the
            cloud's own command to add it to your kubeconfig.
  metrics   Prometheus in the cluster (found on every run anyway), or on this machine (localhost:9090).
  models    API keys in your environment and keychain; models served on this machine (Ollama, LM Studio,
            mistral.rs, llama.cpp, vLLM, Jan). A local model keeps everything on this machine.
  team      your team (Sniffdog Team); one named in this repository (.sniffdog/team.json: the address only);
            one running in the cluster.

Which cluster Sniffdog uses is kept in HOME/connect.json: your kubectl's current context is not changed. A
variable you set yourself (SNIFFDOG_KUBE_CONTEXT, KUBECONFIG, SNIFFDOG_PROMETHEUS_URL) always wins.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from . import files

LOCAL_MODEL_SERVERS = (("LM Studio / mistral.rs", "http://127.0.0.1:1234/v1"), ("Ollama", "http://127.0.0.1:11434/v1"),
                       ("llama.cpp", "http://127.0.0.1:8080/v1"), ("vLLM", "http://127.0.0.1:8000/v1"),
                       ("Jan", "http://127.0.0.1:1337/v1"))
PROBE_SECONDS = 3.0
LOGIN_SECONDS = 6.0  # for the login helper of a cluster that is only being asked whether it answers
LOOK_SECONDS = 8.0  # for all clusters together
ASKED_AT_ONCE = 32
CLOUD_SECONDS = 15.0


# ── what was chosen, and applying it to every command ───────────────────────

def _path() -> Path:
    from .backends import HOME

    return Path(HOME) / "connect.json"


def saved() -> dict:
    return files.read(_path())


def save(**fields) -> None:
    files.change(_path(), lambda was: {k: v for k, v in {**was, **fields, "updated_at": time.time()}.items() if v not in (None, "")})


def ran_before() -> bool:
    return _path().is_file()


CONTEXT, FILE = "SNIFFDOG_KUBE_CONTEXT", "KUBECONFIG"
# variables Sniffdog set itself, here or in the Sniffdog that started this one; one the person set is never changed
_OURS: dict[str, str] = {n: os.environ[n] for n in os.getenv("SNIFFDOG_PINNED", "").split(",") if n and n in os.environ}
CLUSTER_CHOICE = ("chosen_at", "kube_context", "kubeconfig", "prometheus_url")


def for_a_child() -> dict[str, str]:
    """The environment of a Sniffdog command started from this one: it works on the same cluster, and knows who chose it."""
    return {**os.environ, "SNIFFDOG_PINNED": ",".join(_OURS)}


def _theirs(name: str) -> str:
    """The value the person gave this variable; empty when there is none or Sniffdog set it."""
    value = os.getenv(name, "")
    return "" if value == _OURS.get(name) else value


def _same(a: str, b: str) -> bool:
    def full(p: str) -> str:
        return os.path.normcase(os.path.abspath(os.path.expanduser(p)))

    return bool(a and b) and full(a) == full(b)


def _in_their_file(file: str) -> bool:
    """Does the person's own KUBECONFIG (one file or several) include this one?"""
    return any(_same(file, p) for p in _theirs(FILE).split(os.pathsep))


def choose(context: str, file: str) -> str:
    """Use this context of this kubeconfig from now on: here, and in every later run. Returns what stands in the way, if
    the person's own variables do (they win, so nothing is changed)."""
    if _theirs(CONTEXT):
        return f"not changed: {CONTEXT} is set to {_theirs(CONTEXT)} in this terminal, and what you set there wins"
    if _theirs(FILE) and not _in_their_file(file):
        return f"not changed: {FILE} is set in this terminal to a file without this cluster, and what you set there wins"
    file = os.path.abspath(file)
    save(kube_context=context, kubeconfig=file, chosen_at=time.time())
    use(CONTEXT, context)
    if not _theirs(FILE):
        use(FILE, file)  # with the file: two files may use one name for two clusters
    return ""


def use(name: str, value: str) -> None:
    os.environ[name] = _OURS[name] = value


def start_over() -> None:
    """Another command changed the choice: forget what this process had set, and take what is saved now."""
    for name, value in _OURS.items():
        if os.environ.get(name) == value:
            del os.environ[name]
    _OURS.clear()
    apply_saved()


def stay_on_this_cluster(context: str = "") -> None:
    """Keep this session on one cluster: the kubectl context may be switched, or another cluster chosen, in another terminal
    while a change waits. The file is kept with the name: two files may use one name for two clusters."""
    from backend.harness import kube

    if not os.getenv(CONTEXT) and (context := context or kube.current_context()):
        use(CONTEXT, context)
    if not os.getenv(FILE) and Path(kube.default_file()).is_file():
        use(FILE, kube.default_file())


def in_your_shell(command: str) -> str:
    """A kubectl or Helm command as the person can paste it: their own shell may be on another cluster than this screen."""
    from backend.harness import kube

    program, _, rest = command.partition(" ")
    context = os.getenv(CONTEXT, "")
    if program not in ("kubectl", "helm") or not context:
        return command
    own = _theirs(FILE) or kube.default_file()
    file = os.getenv(FILE) or kube.default_file()
    elsewhere = not _theirs(FILE) and not _same(file, own)
    if not elsewhere and kube.current_in(own.split(os.pathsep)) == context:
        return command
    flags = [*(["--kubeconfig", file] if elsewhere else []), "--context" if program == "kubectl" else "--kube-context", context]
    return " ".join([program, *map(_quoted, flags), rest])


def _quoted(word: str) -> str:
    """For the shell people use here: PowerShell and cmd on Windows, sh elsewhere."""
    import re
    import shlex

    if re.fullmatch(r"[\w@:/\\.+-]+", word):
        return word
    return "'" + word.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(word)


def _first_with(context: str, files: list[str]) -> str:
    """The first of several kubeconfig files that has this context: the one Kubernetes would use."""
    from backend.harness import kube

    return next((f for f in files if context in kube.contexts_in(f)), "")


def apply_saved() -> None:
    """Called before every command: what `connect` chose, unless the person set the variable themselves. A context is only
    ever applied together with the file it was chosen from."""
    s = saved()
    context, file = s.get("kube_context") or "", s.get("kubeconfig") or ""
    if not os.getenv(CONTEXT):  # otherwise the cluster is settled: by the person, or by the Sniffdog that started this one
        theirs = [f for f in _theirs(FILE).split(os.pathsep) if f]
        if not file:  # saved by a version that did not note the file
            if context:
                use(CONTEXT, context)
        elif not theirs:  # also when the file is gone: that is said (kube.explain), never answered with another cluster
            use(FILE, file)
            if context:
                use(CONTEXT, context)
        elif context and _in_their_file(file) and (len(theirs) == 1 or _same(_first_with(context, theirs), file)):
            use(CONTEXT, context)
    if not os.getenv("SNIFFDOG_PROMETHEUS_URL") and (store := _store_of(s)):
        for key, name in _METRICS.items():
            if store.get(key) and not os.getenv(name):
                use(name, store[key])


# ── where the metrics are, and the login to them ─────────────────────────────

_METRICS = {"url": "SNIFFDOG_PROMETHEUS_URL", "headers": "SNIFFDOG_PROMETHEUS_HEADERS", "ca": "SNIFFDOG_PROMETHEUS_CA"}
_LOGINS = ("SNIFFDOG_PROMETHEUS_TOKEN", "SNIFFDOG_PROMETHEUS_USER", "SNIFFDOG_PROMETHEUS_PASSWORD")


def _store_of(s: dict) -> dict:
    """The metrics chosen for the cluster in use; what an older version chose was for any cluster."""
    if stores := s.get("metrics") or {}:
        from backend.harness import kube

        if kept := stores.get(kube.current_context()):
            return kept
    return {"url": s["prometheus_url"]} if s.get("prometheus_url") else {}


def measure_there(store: dict, chosen: bool = True) -> None:
    """This process reads the metrics from there: {"url", "headers", "ca"}, or no "url" for what is in the cluster. ``chosen``: a
    person said so; what was only found gets no login."""
    from backend.harness import prometheus, stores

    theirs, url = _theirs(_METRICS["url"]), store.get("url") or ""
    if not chosen or theirs and stores.origin(stores.split_login(theirs)[0]) != stores.origin(url):
        for name in _LOGINS:  # they are for the address they were set with
            os.environ.pop(name, None)
    for key, name in _METRICS.items():
        if store.get(key):
            use(name, store[key])
        else:
            os.environ.pop(name, None)
            _OURS.pop(name, None)
    prometheus.forget_prometheus()


def metrics_settings() -> list[tuple[dict, dict]]:
    return [(there, {n: there.get(n) for n in (*_METRICS.values(), *_LOGINS)}) for there in (os.environ, _OURS)]


def put_back(settings: list[tuple[dict, dict]]) -> None:
    """After a try that led nowhere: as it was, also what the person had set themselves."""
    from backend.harness import prometheus

    for there, was in settings:
        for name, value in was.items():
            if value is None:
                there.pop(name, None)
            else:
                there[name] = value
    prometheus.forget_prometheus()


def keep_metrics(store: dict | None) -> None:
    """From now on this cluster is measured there; ``None``: with what is in the cluster."""
    from backend.harness import kube, stores

    metrics = {k: v for k, v in (saved().get("metrics") or {}).items() if k != kube.current_context()}
    if store:
        metrics[kube.current_context()] = {k: stores.address(v) if k == "url" else v for k, v in store.items() if v}
    save(prometheus_url=None, metrics=metrics)


_THIS_TIME: dict[str, dict] = {}  # logins the keychain could not keep: known until this command ends, and written nowhere


def _login_name(url: str) -> str:
    """A login is for one scheme, host and port: what was typed for https://prom.corp never goes to http://prom.corp:9090."""
    from backend.harness import stores

    return f"metrics {stores.origin(url)}"


def keep_login(url: str, login: dict | None) -> bool:
    """In this machine's keychain and nowhere else; ``None`` forgets it. False: the keychain can't keep it."""
    from . import llm

    name, keychain = _login_name(url), llm._system_keyring()
    _THIS_TIME.pop(name, None)
    try:
        if login is None:
            if keychain is not None:
                keychain.delete_password(llm.SERVICE, name)
        elif keychain is not None:
            keychain.set_password(llm.SERVICE, name, json.dumps(login))
            return True
    except Exception:  # noqa: BLE001 - locked, no such entry, or longer than it takes
        pass
    if login:
        _THIS_TIME[name] = login
    return login is None


def login_for(url: str) -> dict:
    """{"user", "password"} or {"token"} for these metrics; {} when nobody typed one."""
    from . import llm

    name = _login_name(url)
    try:
        kept = _THIS_TIME.get(name) or json.loads(llm.KeyStore()._kept(name) or "{}")
    except ValueError:
        return {}
    return kept if isinstance(kept, dict) else {}


_FINE: set[str] = set()  # places to which a login may go in the open, as somebody has just said


def fine_in_the_open(url: str, said: bool | None = None) -> bool:
    """Whether a login may go to this address over plain http, where others can read it on the way: somebody said so in
    `sniffdog connect` (``said``: what they say now), or wrote the address into the environment themselves."""
    from backend.harness import stores

    place = stores.origin(url)
    if said is not None:
        (_FINE.add if said else _FINE.discard)(place)
        return said
    theirs = _theirs(_METRICS["url"]) or os.getenv("PII_PROMETHEUS_URL", "")
    kept = [s.get("url") or "" for s in (saved().get("metrics") or {}).values() if s.get("open")]
    return place in _FINE or any(u and stores.origin(stores.split_login(u)[0]) == place for u in (theirs, *kept))


def tidy_address(text: str) -> str:
    """What people paste, with or without the last part of the address, as the address Prometheus' API is under."""
    import re

    url = text.strip().rstrip("/")
    url = re.sub(r"/(graph|query|api/v1(/\w+)?|api/prom/push|push)(\?.*)?$", lambda m: "/api/prom" if "prom/push" in m[0] else "", url)
    return url if "://" in url or not url else f"{'http' if re.match(r'(localhost|127[.]|10[.]|192[.]168[.])', url) else 'https'}://{url}"


# ── what was found ───────────────────────────────────────────────────────────

@dataclass
class Cluster:
    context: str
    file: str
    server: str = ""
    ok: bool | None = None  # answered / did not / not asked
    version: str = ""
    problem: str = ""
    fix: str = ""
    current: bool = False  # the one Sniffdog uses now


@dataclass
class CloudCluster:
    cloud: str  # eks | gke | aks
    name: str
    where: str  # region, zone or resource group
    command: list[str] = field(default_factory=list)  # what adds it to the kubeconfig


@dataclass
class LocalModel:
    server: str
    url: str
    models: list[str]


@dataclass
class Found:
    clusters: list[Cluster] = field(default_factory=list)
    cloud: list[CloudCluster] = field(default_factory=list)
    cloud_notes: list[str] = field(default_factory=list)
    metrics: str = ""
    metrics_problem: str = ""  # why there is none, when a cluster answers
    metrics_local: str = ""
    metrics_cloud: list[dict] = field(default_factory=list)  # {"label", "url"}: where this cluster's cloud may keep them
    keys: list[str] = field(default_factory=list)  # providers with a key
    chain: list[str] = field(default_factory=list)  # what the agent would use now
    local: list[LocalModel] = field(default_factory=list)
    team: dict = field(default_factory=dict)  # {"server", "handle", "ok", "problem"} when logged in
    team_hints: list[dict] = field(default_factory=list)  # servers found but not joined
    alertmanager: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def kubeconfig_files() -> list[str]:
    """Every kubeconfig on this machine, most likely first."""
    home = Path.home()
    out: list[str] = []
    for part in (os.getenv("KUBECONFIG") or "").split(os.pathsep):
        if part:
            out.append(part)
    out.append(str(home / ".kube" / "config"))
    kube_dir = home / ".kube"
    if kube_dir.is_dir():
        for p in sorted(kube_dir.iterdir()):
            if p.is_file() and p.name != "config" and (p.suffix in (".yaml", ".yml", ".conf", ".config", "")
                                                       or "config" in p.name) and p.stat().st_size < 2_000_000:
                out.append(str(p))
    for extra in ("/etc/rancher/k3s/k3s.yaml", str(home / ".rd" / "kube" / "config")):
        out.append(extra)
    seen, result = set(), []
    for f in out:
        key = os.path.normcase(os.path.abspath(f))
        if key not in seen and os.path.isfile(f) and os.access(f, os.R_OK):
            seen.add(key)
            result.append(f)
    return result


def _contexts(file: str) -> tuple[list[dict], str]:
    from backend.harness import kube

    try:
        contexts, active = kube._config().list_kube_config_contexts(config_file=file)
    except Exception:  # noqa: BLE001 - not a kubeconfig after all
        return [], ""
    return contexts or [], (active or {}).get("name", "")


def _probe(c: Cluster) -> None:
    from backend.harness import kube, login

    seen = {}
    if c.current and (down := kube.recently_down(c.context)):  # asked a moment ago
        c.ok, c.problem, c.fix = False, down.problem.replace(f" (context {c.context})", ""), down.fix
        return
    try:
        with login.nobody_asked(LOGIN_SECONDS):
            api = kube.api_client(c.context, timeout=PROBE_SECONDS, config_file=c.file)
            seen["server"] = api.configuration.host
            data = kube.get_json(api, "/version", timeout=PROBE_SECONDS)
        seen.update(ok=True, version=str(data.get("gitVersion") or ""))
        if c.current:
            kube.note_up()
    except Exception as exc:  # noqa: BLE001
        problem, fix = (kube.note_down if c.current else kube.explain)(exc, context=c.context)
        seen.update(ok=False, problem=problem.replace(f" (context {c.context})", ""), fix=fix)
    for name, value in seen.items():
        setattr(c, name, value)


def find_clusters() -> list[Cluster]:
    from backend.harness import kube

    in_use = kube.current_context()
    default_file = (os.getenv("KUBECONFIG") or "").split(os.pathsep)[0] or str(Path.home() / ".kube" / "config")
    clusters: list[Cluster] = []
    seen: set[str] = set()
    for f in kubeconfig_files():
        contexts, _ = _contexts(f)
        for ctx in contexts:
            name = ctx.get("name", "")
            if not name or name in seen:
                continue  # the first file that has a context name wins, as kubectl merges them
            seen.add(name)
            clusters.append(Cluster(context=name, file=f, current=name == in_use and (
                os.path.normcase(os.path.abspath(f)) == os.path.normcase(os.path.abspath(default_file))
                or f == os.getenv("KUBECONFIG"))))
    if not clusters:
        return []
    clusters.sort(key=lambda c: not c.current)  # the one in use is asked first, whatever the time allows
    waiting, left = list(clusters), threading.Semaphore(0)

    def ask() -> None:
        while waiting:
            try:
                c = waiting.pop(0)
            except IndexError:
                break
            _probe(c)
        left.release()

    askers = min(ASKED_AT_ONCE, len(clusters))
    for _ in range(askers):  # daemons: one that hangs holds up neither this look nor the end of the program
        threading.Thread(target=ask, daemon=True).start()
    end = time.monotonic() + LOOK_SECONDS
    for _ in range(askers):
        if not left.acquire(timeout=max(0.0, end - time.monotonic())):
            break
    waiting.clear()
    return [replace(c) for c in clusters]  # an answer that comes later changes nothing


def _run_json(cmd: list[str]) -> Any:
    from backend.harness import programs

    exe = programs.find(cmd[0])
    if not exe:
        return None
    r = programs.run([exe, *cmd[1:]], CLOUD_SECONDS)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip().splitlines()[-1][:160] if (r.stderr or r.stdout).strip()
                           else f"{cmd[0]} failed")
    return json.loads(r.stdout or "null")


def find_cloud(known: set[str]) -> tuple[list[CloudCluster], list[str]]:
    """Clusters in the cloud accounts this machine is logged in to that are not in any kubeconfig yet."""
    from backend.harness import programs

    out: list[CloudCluster] = []
    notes: list[str] = []

    def eks():
        data = _run_json(["aws", "eks", "list-clusters", "--output", "json"])
        if data is None:
            return
        region = programs.run([programs.find("aws") or "aws", "configure", "get", "region"], CLOUD_SECONDS).stdout.strip()
        for name in data.get("clusters") or []:
            out.append(CloudCluster("eks", name, region or "default region",
                                    ["aws", "eks", "update-kubeconfig", "--name", name]
                                    + (["--region", region] if region else [])))

    def gke():
        data = _run_json(["gcloud", "container", "clusters", "list", "--format=json"])
        for c in data or []:
            out.append(CloudCluster("gke", c.get("name", ""), c.get("location", ""),
                                    ["gcloud", "container", "clusters", "get-credentials", c.get("name", ""),
                                     "--location", c.get("location", "")]))

    def aks():
        data = _run_json(["az", "aks", "list", "-o", "json"])
        for c in data or []:
            out.append(CloudCluster("aks", c.get("name", ""), c.get("resourceGroup", ""),
                                    ["az", "aks", "get-credentials", "-g", c.get("resourceGroup", ""), "-n",
                                     c.get("name", "")]))

    tasks = {"AWS": eks, "Google Cloud": gke, "Azure": aks}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {name: pool.submit(fn) for name, fn in tasks.items()}
        wait(list(futures.values()), timeout=CLOUD_SECONDS + 2)
    login = {"AWS": "`aws sso login` (or `aws login`)", "Google Cloud": "`gcloud auth login`", "Azure": "`az login`"}
    for name, fut in futures.items():
        if not fut.done() or isinstance(fut.exception(), subprocess.TimeoutExpired):
            notes.append(f"{name}: its CLI did not answer within {CLOUD_SECONDS:.0f} seconds, so its clusters are not listed")
        elif fut.exception() is not None:
            notes.append(cloud_note(name, fut.exception(), login[name]))
    fresh = [c for c in out if c.name and not any(c.name in k for k in known)]
    return fresh, notes


def cloud_note(name: str, error: BaseException, login: str) -> str:
    """Why a cloud's clusters could not be listed, and what to do about it."""
    import textwrap

    text = " ".join(str(error).split())
    if "noregion" in text.lower() or "specify a region" in text.lower():
        return f"{name}: no region is set. Run `aws configure`, or set AWS_REGION, then `sniffdog connect` again, to list its clusters"
    if any(w in text.lower() for w in ("expired", "login", "credentials", "authenticat", "token", "not logged")):
        return f"{name}: the CLI is installed but not logged in. Run {login}, then `sniffdog connect` again, to list its clusters"
    return f"{name}: could not list clusters ({textwrap.shorten(text, 120, placeholder=' …')})"


def find_local_models() -> list[LocalModel]:
    from .net import nearby

    def one(server: str, url: str) -> LocalModel | None:
        try:
            data = nearby(url + "/models", 0.6).json()
            ids = [m.get("id", "") for m in data.get("data") or [] if m.get("id")]
        except Exception:  # noqa: BLE001 - nothing there
            return None
        return LocalModel(server, url, ids) if ids else None

    with ThreadPoolExecutor(max_workers=len(LOCAL_MODEL_SERVERS)) as pool:
        found = list(pool.map(lambda s: one(*s), LOCAL_MODEL_SERVERS))
    return [f for f in found if f]


def find_team(api=None) -> tuple[dict, list[dict], str]:
    """(the team this CLI is on, servers found but not joined, an Alertmanager in the cluster)."""
    from . import addons
    from .backends import load_credentials

    team: dict = {}
    hints: list[dict] = []
    creds = load_credentials()
    if creds:
        t = addons.team()
        team = (t.team_status(creds) if t is not None
                else {"server": creds["server"], "ok": False, "problem": addons.NO_TEAM})
    else:
        for path in [Path.cwd(), *Path.cwd().parents]:
            f = path / ".sniffdog" / "team.json"
            if f.is_file():
                try:
                    server = json.loads(f.read_text(encoding="utf-8")).get("server", "")
                except (OSError, ValueError):
                    server = ""
                if server:
                    hints.append({"server": server, "source": f"this repository ({f})", "ok": _healthy(server)})
                break
        if os.getenv("SNIFFDOG_SERVER_URL") and not os.getenv("SNIFFDOG_TOKEN"):
            hints.append({"server": os.environ["SNIFFDOG_SERVER_URL"], "source": "SNIFFDOG_SERVER_URL",
                          "ok": _healthy(os.environ["SNIFFDOG_SERVER_URL"])})
    alertmanager = ""
    if api is not None:
        from backend.harness import kube

        try:
            svcs = kube.get_json(api, "/api/v1/services", timeout=PROBE_SECONDS).get("items") or []
        except Exception:  # noqa: BLE001
            svcs = []
        for s in svcs:
            meta = s.get("metadata") or {}
            labels, name, ns = meta.get("labels") or {}, meta.get("name", ""), meta.get("namespace", "")
            if not team and (labels.get("app.kubernetes.io/name") == "sniffdog" or name in ("sniffdog",
                                                                                            "sniffdog-server")):
                hints.append({"server": f"service {ns}/{name} in the cluster", "source": "the cluster", "ok": None})
            if not alertmanager and "alertmanager" in name and "operated" not in name:
                alertmanager = f"{ns}/{name}"
    return team, hints, alertmanager


def _healthy(server: str) -> bool:
    import httpx

    try:
        return httpx.get(server.rstrip("/") + "/api/health", timeout=2).status_code < 500
    except Exception:  # noqa: BLE001
        return False


def discover(cloud: bool = True) -> Found:
    """Everything at once; each source has its own time limit, so a slow one never holds up the rest."""
    from . import llm

    f = Found()
    with ThreadPoolExecutor(max_workers=4) as pool:
        clusters = pool.submit(find_clusters)
        local = pool.submit(find_local_models)
        prom_local = pool.submit(_local_prometheus)
        keys = pool.submit(_keys)
        f.clusters = clusters.result()
        f.local = local.result()
        f.metrics_local = prom_local.result()
        f.keys = keys.result()
    f.chain = llm.effective_chain(os.environ, llm.LLMConfig.load())
    known = {c.context for c in f.clusters} | {c.server for c in f.clusters}
    api = None
    using = next((c for c in f.clusters if c.current and c.ok), None) or next((c for c in f.clusters if c.ok), None)
    with ThreadPoolExecutor(max_workers=3) as pool:
        cloud_f = pool.submit(find_cloud, known) if cloud else None
        if using is not None:
            from backend.harness import kube

            try:
                api = kube.api_client(using.context, timeout=PROBE_SECONDS, config_file=using.file)
            except Exception:  # noqa: BLE001
                api = None
        team_f = pool.submit(find_team, api)
        metrics_f = pool.submit(_cluster_prometheus, api) if api is not None else None
        if cloud_f is not None:
            f.cloud, f.cloud_notes = cloud_f.result()
        f.team, f.team_hints, f.alertmanager = team_f.result()
        f.metrics, f.metrics_problem = metrics_f.result() if metrics_f is not None else ("", "")
        if cloud and using is not None and not f.metrics:
            from backend.harness import stores

            f.metrics_cloud = [asdict(s) for s in stores.in_the_cloud(using.context, using.server)]
    return f


def _keys() -> list[str]:
    from . import llm

    store = llm.KeyStore()
    out = []
    for pid, p in llm.PROVIDERS.items():
        try:
            if p.variable() or store.get(pid):
                out.append(pid)
        except Exception:  # noqa: BLE001 - a locked keychain
            continue
    return out


def _local_prometheus() -> str:
    from .net import nearby

    url = "http://127.0.0.1:9090"
    try:
        return url if nearby(url + "/api/v1/status/buildinfo", 0.6).status_code == 200 else ""
    except Exception:  # noqa: BLE001
        return ""


def _cluster_prometheus(api) -> tuple[str, str]:
    """(where it is, "") or ("", why there is none)."""
    from backend.harness import prometheus

    try:
        found = prometheus.find_prometheus(api)
    except Exception:  # noqa: BLE001
        return "", ""
    return (found.label, "") if found else ("", "" if prometheus.why_none() == prometheus.NONE_THERE else " ".join(prometheus.why_none()))
