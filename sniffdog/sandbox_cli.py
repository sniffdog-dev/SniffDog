"""`sniffdog sandbox`: a walled virtual cluster where an agent (or a person) may try anything.

    sniffdog sandbox shop/checkout      # a vCluster with walls, and a copy of checkout inside it
    sniffdog sandbox sbx-k3m9       # how the copy is doing, and what changed against the original
    sniffdog sandbox submit sbx-k3m9       # what changed, sent to the referee (a person approves its live test)
    sniffdog sandbox down sbx-k3m9

The walls are checked, not assumed: a probe in the sandbox must fail to reach the internet, the real cluster's API
and the original workload, and pods that name a folder of their machine or storage from outside must be turned down.
If one of these does not hold, nothing is copied in. ``backend/harness/sandboxes.py`` says who enforces what.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional

import typer
from rich.markup import escape

from backend.harness import programs
from backend.harness import sandboxes as S

NOW: Callable[[], float] = time.time
SLEEP: Callable[[float], None] = time.sleep
FORGET = 7 * 86400  # so long after its end a sandbox that can't be removed is tried again
VCLUSTER_INSTALL = "https://www.vcluster.com/docs/vcluster/#deploy-vcluster"


def _console():
    from . import kit

    return kit.console()


class SandboxError(RuntimeError):
    """A failure to show as one sentence (and what to do)."""

    @property
    def sentence(self) -> str:
        return str(self)


# ── clients ──────────────────────────────────────────────────────────────────

def Host(context: Optional[str] = None, quiet: bool = False):  # noqa: N802 - a name: "the host cluster", as the sandbox code reads it
    """The real cluster (the shared connection): only the sandbox's own namespace is ever written to."""
    from . import kit

    return kit.kube(context, quiet=quiet)


def _host_of(rec: dict):
    """The cluster a sandbox was made in, whichever one is current now."""
    from backend.harness import kube

    context = rec.get("host_context") or None
    if rec.get("cluster") and (now := kube.cluster_id(context)) and now != rec["cluster"]:
        raise SandboxError(f"sandbox {rec['id']} is in another cluster than the one that is called {context or 'in-cluster'} now. Use the "
                           "kubeconfig it was made with")
    return Host(context, quiet=True)


def _d(obj) -> dict:
    from backend.harness.executors import _api_dict

    return _api_dict(obj)


def _inner(kubeconfig: str | dict):
    """Clients for the virtual cluster, from a file or from what would be in it: the admin's is never written down."""
    from kubernetes import client, config

    api = config.new_client_from_config_dict(kubeconfig) if isinstance(kubeconfig, dict) else config.new_client_from_config(kubeconfig)
    api.configuration.retries = 0
    return client.CoreV1Api(api), client.AppsV1Api(api)


def _tool(name: str) -> str:
    found = programs.find(name)
    if not found:
        if name == "vcluster":
            raise SandboxError(f"the vcluster CLI is not installed. It is open source (Apache 2.0): install it from "
                               f"{VCLUSTER_INSTALL}, then run this again.")
        raise SandboxError(f"{name} is not on PATH; the sandbox needs it to reach the virtual cluster.")
    return found


# ── the port-forward to the virtual cluster ──────────────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _windows_process(pid: int, then: Callable[[], None] | None = None) -> str:
    """When a process began and which program it is, or "". ``then`` runs while its number can't go to another process."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    for name in ("GetProcessTimes", "GetExitCodeProcess", "QueryFullProcessImageNameW", "CloseHandle"):
        getattr(k, name).argtypes = None
    handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    held = wintypes.HANDLE(handle)
    try:
        times, code, size = [wintypes.FILETIME() for _ in range(4)], wintypes.DWORD(), wintypes.DWORD(1024)
        path = ctypes.create_unicode_buffer(1024)
        if not k.GetProcessTimes(held, *(ctypes.byref(t) for t in times)) or not k.GetExitCodeProcess(held, ctypes.byref(code)):
            return ""
        if code.value != 259:  # STILL_ACTIVE
            return ""
        k.QueryFullProcessImageNameW(held, 0, path, ctypes.byref(size))
        if then is not None:
            then()
        return f"{times[0].dwHighDateTime << 32 | times[0].dwLowDateTime} {os.path.basename(path.value).lower()}"
    finally:
        k.CloseHandle(held)


def _born(pid: int | None) -> str:
    """What tells a process from every other one that had or will get its number: when it began, and what it runs. "" when there
    is none."""
    if not pid:
        return ""
    if sys.platform == "win32":
        return _windows_process(pid)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as f:
            stat = f.read().rsplit(")", 1)[1].split()
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as f:
            boot = f.read().strip()
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            line = f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        return "" if stat[0] == "Z" else f"{boot} {stat[19]} {line}"
    except (OSError, IndexError):
        pass
    try:  # a Mac has no /proc
        run = subprocess.run(["ps", "-o", "lstart=,command=", "-p", str(pid)], capture_output=True, text=True)
    except OSError:
        return ""
    return " ".join(run.stdout.split()) if run.returncode == 0 else ""


def _forwards(rec: dict) -> bool:
    """Whether the port-forward that was started for this sandbox still runs. A number alone says nothing: after a restart it
    belongs to another program."""
    return bool(rec.get("pid") and rec.get("pid_born")) and _born(rec["pid"]) == rec["pid_born"]


def _stop_forward(rec: dict) -> None:
    if not _forwards(rec):
        return
    if sys.platform == "win32":
        _windows_process(rec["pid"], lambda: subprocess.run([programs.find("taskkill") or "taskkill", "/PID", str(rec["pid"]), "/F"], capture_output=True))
        return
    try:
        os.kill(rec["pid"], 15)
    except OSError:
        pass


def _forward(rec: dict, host_context: str) -> None:
    """Start `kubectl port-forward` to the vCluster in the background, and write down which process that is."""
    kubectl = _tool("kubectl")
    n = S.names(rec["id"])
    log = open(S.store_dir() / f"{rec['id']}.forward.log", "a", encoding="utf-8")  # noqa: SIM115 - the child owns it
    args = [kubectl, "port-forward", "-n", n["namespace"], f"svc/{n['vcluster']}", f"{rec['port']}:443"]
    if host_context:
        args[1:1] = ["--context", host_context]
    kw: dict = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    rec["pid"] = subprocess.Popen(args, **kw).pid
    rec["pid_born"] = _born(rec["pid"])
    S.save(rec)


def _wait_port(port: int, seconds: float = 20) -> bool:
    until = NOW() + seconds
    while NOW() < until:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        SLEEP(0.5)
    return False


def connect(rec: dict) -> None:
    """Make sure the sandbox can be reached (restart the port-forward if it stopped)."""
    if _forwards(rec) and _wait_port(rec["port"], 2):
        return
    _stop_forward(rec)
    _forward(rec, rec.get("host_context") or "")
    if not _wait_port(rec["port"]):
        raise SandboxError(f"could not reach the sandbox's virtual cluster (see {S.store_dir() / (rec['id'] + '.forward.log')})")


# ── up ───────────────────────────────────────────────────────────────────────

def _say(msg: str) -> None:
    _console().print(f"  {msg}")


def _create(fn, body) -> None:
    try:
        fn(body)
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) != 409:  # already there (a re-run): fine
            raise


def _wait(pred: Callable[[], object], seconds: float, every: float = 2.0):
    until = NOW() + seconds
    while True:
        try:
            got = pred()
        except Exception:  # noqa: BLE001 - not there yet
            got = None
        if got:
            return got
        if NOW() >= until:
            return None
        SLEEP(every)


def up(ns: str, name: str, seconds: int, allow: list[tuple[str, int | None]], with_secrets: bool, no_walls: bool,
       progress: Callable[[str], None] = _say) -> dict:
    """Create a sandbox with a copy of ns/name. Returns its record. Raises SandboxError with a sentence."""
    from backend.harness import kube

    vcluster = _tool("vcluster")
    _tool("kubectl")
    version = _vcluster_version(vcluster)
    host = Host()
    try:
        dep = _d(host.apps.read_namespaced_deployment(name, ns))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            raise SandboxError(f"there is no Deployment {name} in {ns}") from None
        raise
    blockers = S.copy_blockers(dep)
    if blockers:
        raise SandboxError("this workload cannot be walled in: " + "; ".join(blockers))
    services = S.selecting(_d(host.core.list_namespaced_service(ns)).get("items") or [], dep)
    cm_names, secret_names = S.referenced(dep)

    sid = S.new_id()
    n = S.names(sid)
    space, now = n["namespace"], NOW()
    rec = {"id": sid, "source": {"namespace": ns, "deployment": name}, "created": now, "expires": now + seconds,
           "status": "creating", "host_context": host.context, "cluster": kube.cluster_id(host.context or None), "namespace": space,
           "port": _free_port(), "pid": None, "kubeconfig": str(S.kubeconfig_path(sid)), "context": n["context"],
           "walls": {"applied": not no_walls, "checked": None, "leaks": []}, "secrets": "values" if with_secrets
           else "placeholders", "allow": [f"{c}:{p}" if p else c for c, p in allow], "notes": [],
           "original": dep}
    S.save(rec)
    try:
        _create(host.core.create_namespace, S.namespace_body(sid, f"{ns}/{name}", rec["expires"]))
        # walls first: nothing runs in this namespace before they exist
        for wall in [] if no_walls else S.walls_bodies(sid, allow):
            _create(lambda b: host.net.create_namespaced_network_policy(space, b), wall)
        quota, sizes = S.limits_bodies(sid, dep)
        _create(lambda b: host.core.create_namespaced_resource_quota(space, b), quota)
        _create(lambda b: host.core.create_namespaced_limit_range(space, b), sizes)
        may_enter(host, sid, dep)
        clock = _start_clock(host, sid, rec)
        pull = _pull_secrets(host, sid, dep, rec["notes"], clock)
        progress(f"[muted]creating the virtual cluster {sid} (vCluster; this takes a minute)…[/]")
        import yaml

        with tempfile.TemporaryDirectory() as empty:  # vcluster refuses a working folder holding anything named "vcluster"
            config = os.path.join(empty, "settings.yaml")
            with open(config, "w", encoding="utf-8") as f:
                yaml.safe_dump(S.settings(version, pull), f)
            args = [vcluster, "create", n["vcluster"], "-n", space, "--connect=false", "-f", config]
            if host.context:
                args += ["--context", host.context]
            run = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, cwd=empty)
        if run.returncode != 0:
            tail = " ".join((run.stderr or run.stdout or "").strip().splitlines()[-3:])[:300]
            raise SandboxError(f"vcluster could not create the virtual cluster: {tail}")
        if clock:
            _hand_to(clock, host, sid, rec)
        secret = _wait(lambda: _d(host.core.read_namespaced_secret(f"vc-{n['vcluster']}", n["namespace"])), 180)
        if not secret or not (secret.get("data") or {}).get("config"):
            raise SandboxError("the virtual cluster started, but its kubeconfig (secret vc-<name>) never appeared")
        raw = yaml.safe_load(base64.b64decode(secret["data"]["config"]).decode("utf-8"))
        _forward(rec, host.context)
        if not _wait_port(rec["port"], 30):
            raise SandboxError("the port-forward to the virtual cluster did not open")
        icore, iapps = _inner(S.kubeconfig(raw, sid, rec["port"]))
        if not _wait(lambda: icore.list_namespace(), 120):
            raise SandboxError("the virtual cluster's API did not answer")
        progress("[ok]✓[/] virtual cluster " + f"[bold]{sid}[/] in namespace {escape(n['namespace'])}")
        through = check_storage(host, icore, sid)
        rec["walls"]["storage"] = not through
        S.save(rec)
        if through:
            raise SandboxError(f"a pod in the sandbox could use {' and '.join(through)}. Nothing was copied in.")

        if no_walls:
            rec["notes"].append("no walls: a person chose --no-walls, so the copy can reach whatever the cluster can")
        else:
            holds, leaks = check_walls(host, icore, dep, services)
            rec["walls"].update(checked=holds, leaks=leaks)
            S.save(rec)
            if holds is not True:
                why = (f"these were reachable from inside: {', '.join(leaks)}" if holds is False
                       else leaks[0] if leaks else "the probe did not finish")
                raise SandboxError(
                    f"the walls do not hold ({why}). Nothing was copied in. The cluster's network plugin must enforce "
                    "NetworkPolicy (Cilium and Calico do; some defaults do not).")
            progress("[ok]✓[/] walls: the internet, the real cluster's API, the original workload, storage from outside and "
                     "folders of its machines are out of reach [muted](each was tried)[/]")

        copied = copy_in(icore, iapps, host, dep, services, cm_names, secret_names, with_secrets, rec["notes"])
        rec["copied"] = copied
        path = S.kubeconfig_path(sid)
        path.touch(mode=0o600)
        path.write_text(yaml.safe_dump(S.kubeconfig(raw, sid, rec["port"], _account(icore, ns, rec["expires"] - NOW()))), encoding="utf-8")
        secrets_word = ("with their values" if with_secrets else "as placeholders (values not copied)")
        progress(f"[ok]✓[/] copied deployment/{escape(name)}, {len(copied['services'])} services, "
                 f"{len(copied['configmaps'])} configmaps"
                 + (f"; {len(copied['secrets'])} secrets {secrets_word}" if copied["secrets"] else ""))
        state = _wait(lambda: _ready(iapps, ns, name), 180, 3)
        rec["status"] = "ready"
        rec["ready_at"] = NOW() if state else None
        S.save(rec)
        _journal(rec, "sandbox.up", f"opened sandbox {sid} with a copy of {ns}/{name}"
                 + (" (walls checked)" if rec["walls"].get("checked") else " (no walls)"), secrets=rec["secrets"])
        if state:
            progress(f"[ok]✓[/] {escape(name)} is running in the sandbox (1 replica)")
        else:
            why = _waiting(icore, ns, dep)
            progress(f"[change]![/] {escape(name)} is not ready yet" + (f": {escape(why)}" if why else "")
                     + " [muted](the sandbox is yours to fix that in)[/]")
        return rec
    except BaseException:
        if rec.get("status") != "ready":
            teardown(rec, host, wait=15)
        raise


def _vcluster_version(vcluster: str) -> tuple[int, ...]:
    try:
        said = subprocess.run([vcluster, "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return ()
    version = S.version_of(said)
    if version and version < S.OLDEST_VCLUSTER:
        raise SandboxError(f"this vcluster CLI is version {'.'.join(map(str, version))}, and the sandbox needs 0.20 or newer: update it from "
                           f"{VCLUSTER_INSTALL}, then run this again.")
    return version


def _refusal(ask: Callable[[], object]) -> str:
    """What the API server says against something that is only shown to it, or "" when it would let it in. An account that may
    not ask is no answer either: that raises. A quota is counted a moment after it was made, and lets nothing in until then."""
    from backend.harness.masking import error_words

    until = NOW() + 20
    while True:
        try:
            ask()
            return ""
        except Exception as exc:  # noqa: BLE001
            said = error_words(exc)
            if getattr(exc, "status", None) not in (400, 403, 422) or " cannot create resource " in said:
                raise
            if "status unknown for quota" not in said:
                return said
            if NOW() >= until:
                raise
        SLEEP(1)


def may_enter(host, sid: str, dep: dict) -> None:
    """Show the copy's pod to the real API server, in the sandbox's namespace and before anything is made: its security level and
    the company's own rules decide, not a list of ours."""
    space = S.names(sid)["namespace"]
    _wait(lambda: host.core.read_namespaced_service_account("default", space), 20, 0.5)  # no pod is let in before it exists
    body, _ = S.deployment_copy(dep)
    try:
        said = _refusal(lambda: host.core.create_namespaced_pod(space, S.walled_pod(body), dry_run="All"))
    except Exception:  # noqa: BLE001 - it can't be asked: then its pods say so themselves
        return
    if said:
        raise SandboxError("this workload cannot be walled in: " + said.split(" is forbidden: ", 1)[-1])


def _pull_secrets(host, sid: str, dep: dict, notes: list[str], clock: dict | None) -> list[str]:
    """Put the logins of its registries into the sandbox's namespace, where its pods use them and nobody inside sees them. They
    go when its time is up."""
    from backend.harness.executors import owned_by_timer

    out = []
    for name in S.pull_secrets(dep):
        try:
            body = S.pull_secret_copy(_d(host.core.read_namespaced_secret(name, dep["metadata"]["namespace"])), sid)
            if clock:
                body["metadata"]["ownerReferences"] = owned_by_timer(clock)
            _create(lambda b: host.core.create_namespaced_secret(S.names(sid)["namespace"], b), body)
            out.append(body["metadata"]["name"])
        except Exception:  # noqa: BLE001
            notes.append(f"the pull secret {name} could not be read, so a private image can't be pulled in the sandbox")
    return out


def _start_clock(host, sid: str, rec: dict) -> dict | None:
    """The Job that ends the sandbox when its time is up, whether or not anybody comes back."""
    try:
        made = _d(host.batch.create_namespaced_job(S.names(sid)["namespace"], S.clock_body(sid, rec["expires"] - NOW())))
        return {"name": made["metadata"]["name"], "uid": made["metadata"]["uid"]}
    except Exception:  # noqa: BLE001 - not allowed here: then whoever runs `sniffdog sandbox` next ends it, as before
        rec["ends_by_itself"] = False
        return None


def _hand_to(clock: dict, host, sid: str, rec: dict) -> None:
    """Let the clock own what runs: the control plane (a StatefulSet or a Deployment, as its chart likes), and the Services: to
    the first of them belongs everything that is made inside."""
    from backend.harness.executors import owned_by_timer

    space, owned, handed = S.names(sid)["namespace"], {"metadata": {"ownerReferences": owned_by_timer(clock)}}, []
    try:
        for api, kind in ((host.apps, "stateful_set"), (host.apps, "deployment"), (host.core, "service")):
            for found in _d(getattr(api, f"list_namespaced_{kind}")(space, label_selector="app=vcluster")).get("items") or []:
                getattr(api, f"patch_namespaced_{kind}")(found["metadata"]["name"], space, owned)
                handed.append(kind if kind == "service" else "control plane")
    except Exception:  # noqa: BLE001 - whoever runs `sniffdog sandbox` next ends it
        handed = []
    rec["ends_by_itself"] = {"control plane", "service"} <= set(handed)
    S.save(rec)


def _account(icore, ns: str, seconds: float) -> str:
    """The token of the account that may work in the sandbox, for as long as it lives."""
    from kubernetes import client

    account, reads, works = S.account_bodies(ns)
    rbac = client.RbacAuthorizationV1Api(icore.api_client)
    _create(lambda b: icore.create_namespaced_service_account("kube-system", b), account)
    _create(rbac.create_cluster_role_binding, reads)
    for space, binding in works:
        _create(lambda b: rbac.create_namespaced_role_binding(space, b), binding)
    made = icore.create_namespaced_service_account_token(S.ACCOUNT, "kube-system", {
        "apiVersion": "authentication.k8s.io/v1", "kind": "TokenRequest", "spec": {"expirationSeconds": max(600, int(seconds))}})
    return _d(made)["status"]["token"]


def check_storage(host, icore, sid: str) -> list[str]:
    """What of the real cluster's storage a pod in the sandbox could still use; [] when both are turned down."""
    from kubernetes import client

    out, (folder, server) = [], S.tries(sid)
    inside = client.AdmissionregistrationV1Api(icore.api_client)
    try:
        for policy, binding in S.rules():
            _create(inside.create_validating_admission_policy, policy)
            _create(inside.create_validating_admission_policy_binding, binding)
    except Exception:  # noqa: BLE001 - what counts is whether they hold
        pass

    def turned_down(ask, because: str) -> bool:
        """For this reason and not for another one, which would say nothing about the storage."""
        try:
            return because in _refusal(ask).lower()
        except Exception:  # noqa: BLE001 - it can't be asked, so it is not known
            return False

    if not _wait(lambda: turned_down(lambda: icore.create_namespaced_pod("default", server, dry_run="All"), "storage from outside"), 45, 1.5):
        out.append("network storage from outside (NFS, CSI and the like)")
    if not turned_down(lambda: host.core.create_namespaced_pod(S.names(sid)["namespace"], folder, dry_run="All"), "hostpath"):
        out.append("the folders of its machine (this cluster does not enforce Pod Security levels)")
    return out


def _dns_ready(icore) -> bool:
    """Whether the virtual cluster's DNS has a ready address (it starts a little after the cluster's API)."""
    eps = _d(icore.read_namespaced_endpoints("kube-dns", "kube-system"))
    return any(sub.get("addresses") for sub in eps.get("subsets") or [])


def check_walls(host: Host, icore, dep: dict, services: list[dict]) -> tuple[bool | None, list[str]]:
    # the probe's positive control is this DNS: probing before it runs would fail the walls for no reason
    if not _wait(lambda: _dns_ready(icore), 120, 3):
        return None, ["the virtual cluster's DNS did not start within 2 minutes, so the walls could not be checked"]
    targets = [("internet", "1.1.1.1:443"), ("the cloud's own login service", "169.254.169.254:80")]
    try:
        k = _d(host.core.read_namespaced_service("kubernetes", "default"))
        targets.append(("the real cluster's API", f"{k['spec']['clusterIP']}:{k['spec']['ports'][0]['port']}"))
    except Exception:  # noqa: BLE001
        pass
    for svc in services[:2]:
        spec = svc.get("spec") or {}
        ip, ports = spec.get("clusterIP"), spec.get("ports") or []
        if ip and ip != "None" and ports:
            targets.append((f"the original {svc['metadata']['name']} Service", f"{ip}:{ports[0].get('port')}"))
    body = S.probe_pod(targets, "kube-dns.kube-system.svc.cluster.local:53")
    try:
        icore.delete_namespaced_pod(body["metadata"]["name"], "default")
    except Exception:  # noqa: BLE001
        pass
    _wait(lambda: _gone(icore, body["metadata"]["name"]), 30)
    icore.create_namespaced_pod("default", body)
    done = _wait(lambda: (_d(icore.read_namespaced_pod(body["metadata"]["name"], "default")).get("status") or {})
                 .get("phase") in ("Succeeded", "Failed"), 150, 3)
    if not done:
        return None, ["the probe pod did not finish (it may not have been able to pull "
                      f"{S.PROBE_IMAGE}; set SNIFFDOG_PROBE_IMAGE to a mirror)"]
    log = icore.read_namespaced_pod_log(body["metadata"]["name"], "default")
    try:
        icore.delete_namespaced_pod(body["metadata"]["name"], "default")
    except Exception:  # noqa: BLE001
        pass
    return S.read_probe(log, targets)


def _gone(icore, pod: str) -> bool:
    try:
        icore.read_namespaced_pod(pod, "default")
        return False
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "status", None) == 404


def copy_in(icore, iapps, host: Host, dep: dict, services: list[dict], cm_names: set[str], secret_names: set[str],
            with_secrets: bool, notes: list[str]) -> dict:
    ns = dep["metadata"]["namespace"]
    _create(icore.create_namespace, {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})
    if account := S.service_account(dep):  # no pod is let in without it
        _create(lambda b: icore.create_namespaced_service_account(ns, b), account)
    copied = {"configmaps": [], "secrets": [], "services": []}
    for cm in sorted(cm_names):
        try:
            body = S.configmap_copy(_d(host.core.read_namespaced_config_map(cm, ns)))
        except Exception:  # noqa: BLE001
            notes.append(f"configmap {cm} could not be read, so it is missing in the sandbox")
            continue
        _create(lambda b: icore.create_namespaced_config_map(ns, b), body)
        copied["configmaps"].append(cm)
    for sec in sorted(secret_names):
        try:
            body = S.secret_copy(_d(host.core.read_namespaced_secret(sec, ns)), with_secrets)
        except Exception:  # noqa: BLE001
            notes.append(f"secret {sec} could not be read, so it is missing in the sandbox")
            continue
        _create(lambda b: icore.create_namespaced_secret(ns, b), body)
        copied["secrets"].append(sec)
    for svc in services:
        _create(lambda b: icore.create_namespaced_service(ns, b), S.service_copy(svc))
        copied["services"].append(svc["metadata"]["name"])
    body, more = S.deployment_copy(dep)
    notes.extend(more)
    _runtime_class(icore, host, body, notes)
    _create(lambda b: iapps.create_namespaced_deployment(ns, b), body)
    return copied


def _runtime_class(icore, host, body: dict, notes: list[str]) -> None:
    """The virtual cluster lets a pod with a runtime class in only if it knows the class; which one it is stays as it was."""
    from kubernetes import client

    pod = body["spec"]["template"]["spec"]
    if not (name := pod.get("runtimeClassName")):
        return
    try:
        real = _d(client.NodeV1Api(host.api).read_runtime_class(name))
        _create(client.NodeV1Api(icore.api_client).create_runtime_class,
                {"apiVersion": "node.k8s.io/v1", "kind": "RuntimeClass", "metadata": {"name": name}, "handler": real["handler"]})
    except Exception:  # noqa: BLE001
        pod.pop("runtimeClassName")
        notes.append(f"its runtime class {name} could not be read, so it runs with the usual one in the sandbox")


def _ready(iapps, ns: str, name: str) -> bool:
    st = _d(iapps.read_namespaced_deployment(name, ns)).get("status") or {}
    return (st.get("availableReplicas") or 0) >= 1


def _waiting(icore, ns: str, dep: dict) -> str:
    labels = ((dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    try:
        pods = _d(icore.list_namespaced_pod(ns, label_selector=",".join(f"{k}={v}" for k, v in labels.items())))
    except Exception:  # noqa: BLE001
        return ""
    for p in pods.get("items") or []:
        for c in (p.get("status") or {}).get("containerStatuses") or []:
            w = (c.get("state") or {}).get("waiting") or {}
            if w.get("reason"):
                return w["reason"] + (f" ({w['message'][:120]})" if w.get("message") else "")
    return ""


def _journal(rec: dict, kind: str, words: str, **detail) -> None:
    from backend.harness import journal

    src = rec.get("source") or {}
    journal.write(kind, words, ref=rec["id"], namespace=src.get("namespace", ""), workload=src.get("deployment", ""),
                  detail=detail, context=rec.get("host_context") or "")


def _gone_or_why(host, namespace: str) -> str | None:
    """None when the namespace is gone; else what keeps it, as far as Kubernetes says."""
    try:
        return S.held_up(_d(host.core.read_namespace(namespace)))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return None
        return f"it could not be read ({str(exc).splitlines()[0][:120]})"


def teardown(rec: dict, host=None, wait: float = 60) -> list[str]:
    """Remove everything a sandbox made, and say it is gone only when it is. What is still going keeps its record, so that the
    next `sniffdog sandbox` finishes it. Returns what happened."""
    out, n = [], S.names(rec["id"])
    _stop_forward(rec)
    try:
        host = host or _host_of(rec)
    except SandboxError as e:
        return [f"could not remove sandbox {rec['id']}: {e}"]
    except Exception as e:  # noqa: BLE001 - the context is gone, or the login
        return [f"could not reach {rec.get('host_context') or 'the cluster'} to remove sandbox {rec['id']} ({str(e).splitlines()[0][:120]})"]
    vcluster = programs.find("vcluster")
    if vcluster and rec.get("status") != "removing":
        args = [vcluster, "delete", n["vcluster"], "-n", n["namespace"]]
        if rec.get("host_context"):
            args += ["--context", rec["host_context"]]
        try:
            with tempfile.TemporaryDirectory() as empty:  # as for create: never the person's working folder
                subprocess.run(args, capture_output=True, text=True, timeout=300, cwd=empty)
        except Exception:  # noqa: BLE001 - deleting the namespace below removes it anyway
            pass
    for delete in (getattr(host.rbac, "delete_cluster_role_binding", None), getattr(host.rbac, "delete_cluster_role", None)):
        try:  # older sandboxes had rights for the whole cluster, which a namespace does not take with it
            delete(f"vc-{n['vcluster']}-v-{n['namespace']}"[:63].rstrip("-"))
        except Exception:  # noqa: BLE001 - there is none, or it is not ours to remove
            pass
    try:
        host.core.delete_namespace(n["namespace"], propagation_policy="Background")
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) not in (404, 409):  # 409: it is on its way out already
            rec["status"] = "teardown_failed"
            S.save(rec)
            return [f"could not remove namespace {n['namespace']}: {str(exc).splitlines()[0][:120]}"]
        if exc.status == 404:
            out.append(f"namespace {n['namespace']} was already gone")
    if not out:
        until, why = NOW() + wait, _gone_or_why(host, n["namespace"])
        while why is not None and NOW() < until:
            SLEEP(2)
            why = _gone_or_why(host, n["namespace"])
        if why is not None:
            rec["status"] = "removing"
            S.save(rec)
            return [f"could not see namespace {n['namespace']} go yet: Kubernetes is still removing it"
                    + (f" ({why})" if why else "") + ". `sniffdog sandbox` looks again and says when it is gone"]
        out.append(f"removed namespace {n['namespace']}")
    if rec.get("source"):
        _journal(rec, "sandbox.down", f"closed sandbox {rec['id']}")
    try:
        S.remove_record(rec["id"])
    except ValueError:  # a namespace label that is not one of our ids: nothing stored here
        pass
    return out


# ── status, diff and submit ──────────────────────────────────────────────────

def inspect(rec: dict) -> dict:
    """How the copy is doing and what changed against the original."""
    connect(rec)
    icore, iapps = _inner(rec["kubeconfig"])
    src = rec["source"]
    try:
        now_dep = _d(iapps.read_namespaced_deployment(src["deployment"], src["namespace"]))
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 404:
            return {"exists": False, "patches": [], "words": [], "unsupported": ["the copy was deleted in the sandbox"]}
        raise
    patches, words, unsupported = S.diff(rec["original"], now_dep)
    labels = ((now_dep.get("spec") or {}).get("selector") or {}).get("matchLabels") or {}
    pods = _d(icore.list_namespaced_pod(src["namespace"], label_selector=",".join(
        f"{k}={v}" for k, v in labels.items()))).get("items") or []
    restarts = sum(c.get("restartCount") or 0 for p in pods for c in (p.get("status") or {}).get("containerStatuses")
                   or [])
    ready = (now_dep.get("status") or {}).get("availableReplicas") or 0
    started = [_ts((p.get("status") or {}).get("startTime")) for p in pods]
    oldest = min([t for t in started if t] or [NOW()])
    return {"exists": True, "patches": patches, "words": words, "unsupported": unsupported, "restarts": restarts,
            "ready": ready >= 1, "running_minutes": round((NOW() - oldest) / 60, 1),
            "waiting": _waiting(icore, src["namespace"], now_dep)}


def _ts(text):
    from backend.harness.casualties import ts

    return ts(text)


def submission(rec: dict, info: dict, claim: dict | None) -> dict:
    src = rec["source"]
    summary = (f"tried in sandbox {rec['id']}: the changed copy ran {info.get('running_minutes', 0):g} min, "
               f"{info.get('restarts', 0)} restarts, {'ready' if info.get('ready') else 'not ready'}"
               + (f"; not included: {'; '.join(info['unsupported'])}" if info.get("unsupported") else ""))
    payload = {"workload": dict(src), "change": info["patches"][:3], "incident": {"summary": summary[:500]}}
    if claim:
        payload["claim"] = claim
    return payload


# ── the commands ─────────────────────────────────────────────────────────────

def _pick(sid: Optional[str]) -> dict:
    con = _console()
    if sid:
        try:
            rec = S.load(sid)
        except ValueError as e:
            con.print(f"[red]error:[/] {escape(str(e))}")
            raise typer.Exit(2) from None
        if rec is None:
            con.print(f"[red]error:[/] no sandbox {escape(sid)} on this machine. [accent]sniffdog sandbox[/] "
                      "shows them.")
            raise typer.Exit(1)
        return rec
    live = [r for r in S.all_records() if S.live(r, NOW())]
    if not live:
        con.print("No sandbox is running. Start one with [accent]sniffdog sandbox <namespace>/<deployment>[/].")
        raise typer.Exit(1)
    return live[0]


def _fail(e: Exception) -> None:
    from . import kit

    kit.fail(e)


def up_cmd(target: str = typer.Argument(..., metavar="NAMESPACE/DEPLOYMENT"),
           for_: str = typer.Option("2h", "--for", help="how long it lives: 10m to 24h"),
           allow: Optional[list[str]] = typer.Option(None, "--allow", help="CIDR[:PORT] the copy may reach "
                                                                            "(repeatable; a person only)"),
           with_secrets: bool = typer.Option(False, "--with-secrets", help="copy Secret values (a person only)"),
           no_walls: bool = typer.Option(False, "--no-walls", help="skip the walls (a person only)"),
           as_json: bool = typer.Option(False, "--json")):
    """Start a walled virtual cluster with a copy of one Deployment. Nothing in the real workload changes."""
    from backend.harness.undo import parse_duration

    con = _console()
    ns, _, name = target.rpartition("/")
    if not ns or not name:
        con.print("[red]error:[/] give it as namespace/deployment, e.g. shop/checkout")
        raise typer.Exit(2)
    if allow or with_secrets or no_walls:
        from .cli import _require_person

        _require_person("opening the sandbox's walls or copying secret values")
    try:
        seconds = parse_duration(for_, low=S.MIN_SECONDS, high=S.MAX_SECONDS)
        allowed = S.parse_allow(allow or [])
    except ValueError as e:
        con.print(f"[red]error:[/] {escape(str(e))}")
        raise typer.Exit(2) from None
    try:
        rec = up(ns, name, seconds, allowed, with_secrets, no_walls, progress=(lambda m: None) if as_json else _say)
    except typer.Exit:
        raise
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    from . import telemetry

    telemetry.event("sandbox", outcome="up", walls=bool(rec["walls"].get("checked")), secrets=with_secrets)
    if as_json:
        typer.echo(json.dumps({k: v for k, v in rec.items() if k != "original"}, indent=2, default=str))
        return
    for note in rec.get("notes") or []:
        con.print(f"  [muted]note: {escape(note)}[/]")
    kc = rec["kubeconfig"]
    when = time.strftime("%H:%M", time.localtime(rec["expires"]))
    con.print(f"\n  [muted]use it:[/]   kubectl --kubeconfig {escape(kc)} get pods -n {escape(ns)}")
    con.print(f"  [muted]done:[/]     [accent]sniffdog sandbox submit {rec['id']}[/]  [muted]sends what changed to the "
              "referee[/]")
    con.print(f"  [muted]expires:[/]  {when}. [accent]sniffdog sandbox down {rec['id']}[/] removes it now "
              + ("[muted](what runs in it ends then by itself, even if this machine is off)[/]" if rec.get("ends_by_itself") else
                 "[muted](it goes the next time you run sniffdog sandbox)[/]"))


def status_cmd(sandbox_id: Optional[str] = typer.Argument(None), as_json: bool = typer.Option(False, "--json")):
    """How the copy is doing in the sandbox, and what changed against the original."""
    con = _console()
    rec = _pick(sandbox_id)
    try:
        info = inspect(rec)
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    if as_json:
        out = {**info, "id": rec["id"], "source": rec["source"], "expires": rec["expires"]}
        out["patches"] = [{**p, "env": {k: None if v is None else "…" for k, v in (p.get("env") or {}).items()}}
                          if p.get("env") else p for p in info["patches"]]  # env values are never shown
        typer.echo(json.dumps(out, indent=2, default=str))
        return
    src = f"{rec['source']['namespace']}/{rec['source']['deployment']}"
    health = ("[ok]running[/]" if info.get("ready") else "[change]not ready[/]") + (
        f", {info['restarts']} restarts" if info.get("restarts") else "") + (
        f" [muted]({escape(info['waiting'])})[/]" if info.get("waiting") else "")
    con.print(f"  [bold]{rec['id']}[/]  copy of {escape(src)}: {health}, up {info.get('running_minutes', 0):g} min")
    if info["words"]:
        con.print("  changed against the original:")
        for w in info["words"]:
            con.print(f"    [change]·[/] {escape(w)}")
    else:
        con.print("  [muted]nothing submittable has changed yet[/]")
    for u in info["unsupported"]:
        con.print(f"    [muted]· not submittable: {escape(u)}[/]")
    if info["patches"]:
        con.print(f"  next: [accent]sniffdog sandbox submit {rec['id']}[/]")


def submit_cmd(sandbox_id: Optional[str] = typer.Argument(None),
               metric: Optional[str] = typer.Option(None, "--metric", help="what the fix should move, e.g. error_rate"),
               direction: str = typer.Option("down", "--direction", help="down or up"),
               min_effect: float = typer.Option(15.0, "--min-effect", help="percent"),
               agent: str = typer.Option(os.getenv("SNIFFDOG_AGENT", "claude"), "--agent",
                                         help="the agent the fix is recorded under")):
    """Send what changed in the sandbox to the referee. A person approves its test on live traffic."""
    con = _console()
    rec = _pick(sandbox_id)
    try:
        info = inspect(rec)
    except Exception as e:  # noqa: BLE001
        _fail(e)
        return
    if not info["patches"]:
        con.print("Nothing to submit: no image, env or resources change in the sandbox."
                  + (" Also changed, but not submittable: " + "; ".join(info["unsupported"]) if info["unsupported"]
                     else ""))
        raise typer.Exit(1)
    claim = {"metric": metric, "direction": direction, "min_effect_pct": min_effect} if metric else None
    payload = submission(rec, info, claim)
    from .backends import get_backend
    from .cli import _run
    from .referee_cli import _card

    b = _run(get_backend)
    if getattr(b, "mode", "") == "local":
        _run(lambda: b.ensure_agent(agent))
    result = _run(lambda: b.referee_submit(payload, agent))
    rec.setdefault("submissions", []).append(result["submission_id"])
    S.save(rec)
    _journal(rec, "sandbox.submit", f"sent to the referee as {result['submission_id']}: " + "; ".join(info["words"]),
             submission=result["submission_id"])
    _card(b, con, _run, result["submission_id"])
    if len(info["patches"]) > 3:
        con.print("  [muted]only the first 3 containers' changes were submitted (the referee's limit)[/]")


def down_cmd(sandbox_id: Optional[str] = typer.Argument(None)):
    """Remove a sandbox now: the virtual cluster, its namespace and the copy."""
    con = _console()
    lines = teardown(_pick(sandbox_id))
    for line in lines:
        con.print(f"  [ok]✓[/] {escape(line)}" if not line.startswith("could not") else f"  [bad]✗[/] {escape(line)}")
    if any(line.startswith("could not") for line in lines):
        raise typer.Exit(1)


def list_cmd(as_json: bool = typer.Option(False, "--json")):
    """Sandboxes on this machine."""
    con = _console()
    recs = S.all_records()
    if not as_json and programs.find("vcluster"):  # only where sandboxes are used is the cluster asked about them
        from . import kit

        try:
            for sid in _expired_of_others(kit.kube(quiet=True)):
                con.print(f"  [muted]removing sandbox {escape(sid)}, which somebody else left here after its time[/]")
        except Exception:  # noqa: BLE001 - no cluster: the records are shown all the same
            pass
    if as_json:
        typer.echo(json.dumps([{k: v for k, v in r.items() if k != "original"} for r in recs], indent=2, default=str))
        return
    if not recs:
        con.print("No sandboxes. Start one with [accent]sniffdog sandbox <namespace>/<deployment>[/].")
        return
    from rich.table import Table

    t = Table(box=None, header_style="muted", pad_edge=False, padding=(0, 2))
    for col in ("id", "copy of", "status", "walls", "expires"):
        t.add_column(col, no_wrap=True)
    for r in recs:
        expired = NOW() >= (r.get("expires") or 0)
        walls = {True: "[ok]checked[/]", False: "[bad]leaked[/]", None: "[muted]-[/]"}[r.get("walls", {}).get("checked")]
        if not r.get("walls", {}).get("applied", True):
            walls = "[bad]none[/]"
        t.add_row(r["id"], f"{r['source']['namespace']}/{r['source']['deployment']}",
                  "[change]expired[/]" if expired else escape(r.get("status", "?")), walls,
                  time.strftime("%b %d %H:%M", time.localtime(r.get("expires") or 0)))
    con.print(t)
    live = [r for r in recs if S.live(r, NOW())]
    if live:
        con.print()
        status_cmd(live[0]["id"], as_json=False)


def _expire_quietly() -> None:
    """Expired sandboxes go away the next time any sandbox command runs: nobody has to remember a cleanup."""
    records = S.all_records()
    ended = [r for r in records if NOW() >= (r.get("expires") or 0) or r.get("status") == "removing" or r.get("status") in
             ("creating", "teardown_failed") and NOW() - (r.get("created") or 0) > 1800]
    con = _console()
    for r in ended:
        going = r.get("status") == "removing"
        lines = teardown(r, wait=0 if going else 20)
        bad = [x for x in lines if x.startswith("could not")]
        for x in bad:
            con.print(f"  [change]![/] [muted]{escape(x)}[/]")
        if bad and NOW() - (r.get("expires") or 0) > FORGET:  # a cluster that is gone for good must not be asked for every time
            S.remove_record(r["id"])
            con.print(f"  [muted]not asked for again: if that cluster still exists, delete its namespace {escape(S.names(r['id'])['namespace'])}[/]")
        if not bad:
            con.print(f"  [muted]{'sandbox' if going else 'removed the expired sandbox'} {escape(r['id'])}{' is gone now' if going else ''}[/]")


def _expired_of_others(host) -> list[str]:
    """Remove sandboxes in this cluster whose time is up and that no record here knows: a teammate's, or of a laptop that is gone.
    Each is a namespace that Sniffdog made and marked, with its own end written on it."""
    try:
        found = _d(host.core.list_namespace(label_selector=S.SANDBOX_LABEL)).get("items") or []
    except Exception:  # noqa: BLE001 - this account may not list them
        return []
    gone = []
    for sid in S.expired_elsewhere(found, {r["id"] for r in S.all_records()}, NOW()):
        try:
            host.core.delete_namespace(S.names(sid)["namespace"], propagation_policy="Background")
            gone.append(sid)
        except Exception:  # noqa: BLE001
            continue
    return gone


def sandbox_cmd(
    what: Optional[str] = typer.Argument(None, metavar="[NAMESPACE/DEPLOYMENT | ID | submit [ID] | down [ID]]",
                                         help="a workload opens a sandbox with a copy of it; an id shows one; "
                                              "nothing shows yours"),
    sid: Optional[str] = typer.Argument(None, hidden=True),
    for_: str = typer.Option("2h", "--for", help="how long a new sandbox lives: 10m to 24h"),
    allow: Optional[list[str]] = typer.Option(None, "--allow", help="CIDR[:PORT] the copy may reach (repeatable; "
                                                                     "a person only)"),
    with_secrets: bool = typer.Option(False, "--with-secrets", help="copy Secret values (a person only)"),
    no_walls: bool = typer.Option(False, "--no-walls", help="skip the walls (a person only)"),
    metric: Optional[str] = typer.Option(None, "--metric", help="with submit: what the fix should move, e.g. "
                                                                 "error_rate"),
    direction: str = typer.Option("down", "--direction", help="with submit: down or up"),
    min_effect: float = typer.Option(15.0, "--min-effect", help="with submit: percent"),
    agent: str = typer.Option(os.getenv("SNIFFDOG_AGENT", "claude"), "--agent",
                              help="with submit: the agent the fix is recorded under"),
    as_json: bool = typer.Option(False, "--json"),
):
    """A walled copy of a workload to experiment on. Its pods can't reach production, its storage or the machines they run on.

    sniffdog sandbox shop/checkout     (open one: a virtual cluster with walls and a copy of checkout)
    sniffdog sandbox                   (yours, and how the newest is doing)
    sniffdog sandbox submit [ID]       (send what changed to the referee; a person approves its live test)
    sniffdog sandbox down [ID]         (remove it now; what runs in it also ends by itself when its time is up)
    """
    _expire_quietly()
    if what == "submit":
        return submit_cmd(sid, metric=metric, direction=direction, min_effect=min_effect, agent=agent)
    if what == "down":
        return down_cmd(sid)
    if what is None:
        return list_cmd(as_json=as_json)
    if what.startswith("sbx-"):
        return status_cmd(what, as_json=as_json)
    return up_cmd(what, for_=for_, allow=allow, with_secrets=with_secrets, no_walls=no_walls, as_json=as_json)


def register(app: typer.Typer) -> None:
    app.command("sandbox", rich_help_panel="Changes")(sandbox_cmd)