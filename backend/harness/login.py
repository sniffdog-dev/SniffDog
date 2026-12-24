"""The program a kubeconfig names to log in (aws, gke-gcloud-auth-plugin, kubelogin...), run so that a person learns what it
wants.

The client library runs it without a time limit. When it fails, the library writes a line to a log and goes on without a
login, so the cluster answers "unauthorized" and nobody learns that a session has expired or a program is missing. Here it
runs once per login and not once per connection, what it says to the person reaches the person, it is stopped when nobody
answers it, and a failure says which program failed, with what, and how to log in again.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from . import programs

SHOW_AFTER = 3.0  # seconds after which what a slow helper says is shown to the person
PATIENCE, PATIENCE_ALONE = 180.0, 20.0  # how long it may take with a person at the terminal, and without one
KEEP_WITHOUT_END = 600.0  # a login that does not say when it ends is used this long
EARLY = 360.0  # a login is asked for again this long before it ends (the client library does so 300 seconds before)

# program -> (how to get it, how to log in again)
KNOWN = {
    "aws": ("Install the AWS CLI (https://aws.amazon.com/cli)", "aws sso login"),
    "aws-iam-authenticator": ("Install aws-iam-authenticator, or run `aws eks update-kubeconfig` to use the AWS CLI instead",
                              "aws sso login"),
    "gke-gcloud-auth-plugin": ("Run `gcloud components install gke-gcloud-auth-plugin`", "gcloud auth login"),
    "gcloud": ("Install the Google Cloud CLI (https://cloud.google.com/sdk)", "gcloud auth login"),
    "kubelogin": ("Run `az aks install-cli`, which installs kubelogin", "az login"),
    "az": ("Install the Azure CLI (https://aka.ms/azure-cli)", "az login"),
    "kubectl-oidc_login": ("Run `kubectl krew install oidc-login`", ""),
    "doctl": ("Install doctl (https://docs.digitalocean.com/reference/doctl)", "doctl auth init"),
    "tsh": ("Install Teleport's tsh", "tsh login"),
    "oci": ("Install the Oracle Cloud CLI", "oci session authenticate"),
}


class LoginProblem(Exception):
    """Logging in to the cluster did not work: what is wrong, and what to do."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(f"{problem} {fix}")
        self.problem, self.fix = problem, fix


class Refused(BaseException):
    """Carries a LoginProblem out of the client library, which swallows every ordinary exception on this way."""

    def __init__(self, problem: LoginProblem) -> None:
        super().__init__(str(problem))
        self.problem = problem


_KEPT: dict[str, tuple[float, dict]] = {}
_LOCKS: dict[str, threading.Lock] = {}  # one run of a login at a time: several threads connect at once, a browser opens once
_HERE = threading.local()
_RUNNING: list[str] = []
_FEW = threading.Semaphore(6)  # helpers at once while many clusters are only asked whether they answer: each is a whole program


@contextlib.contextmanager
def nobody_asked(patience: float):
    """In this thread: a look at whether a cluster answers. No login may ask the person for anything, or take long."""
    _HERE.patience = patience
    try:
        yield
    finally:
        _HERE.patience = None


def person_there() -> bool:
    if getattr(_HERE, "patience", None):
        return False
    return bool(sys.stdin and sys.stderr and sys.stdin.isatty() and sys.stderr.isatty())


def _name(args: list[str]) -> str:
    name = re.split(r"[\\/]", args[0])[-1].lower()
    name = re.sub(r"\.(exe|cmd|bat)$", "", name)
    return "kubectl-oidc_login" if name == "kubectl" and "oidc-login" in args[1:3] else name


def forget() -> None:
    """The cluster refused what a helper gave, or the person logs in anew: the next connection asks the helper again."""
    _KEPT.clear()


def running() -> str:
    """The helper that is logging in right now, by name."""
    return next(iter(_RUNNING), "")


def _again(name: str, args: list[str], env: dict) -> str:
    """The command that logs in again, for the same account as the helper."""
    command = KNOWN.get(name, ("", ""))[1]
    if not command:
        return "Log in the way you do for kubectl, until `kubectl get nodes` answers. Then run this again."
    if command == "aws sso login":
        given = args[args.index("--profile") + 1] if "--profile" in args[:-1] else env.get("AWS_PROFILE", "")
        command += f" --profile {given}" if given else ""
        return f"Log in again (`{command}`, or the way you usually log in to AWS), then run this again."
    return f"Log in again (`{command}`), then run this again."


def _said(text: str) -> str:
    """The line of a helper's output that says what is wrong: the last one that is not empty or only decoration."""
    lines = [" ".join(ln.split()) for ln in text.splitlines()]
    telling = [ln for ln in lines if re.search(r"[A-Za-z]{3}", ln)]
    worst = [ln for ln in telling if re.search(r"(?i)error|expired|denied|invalid|unable|cannot|could not|not found|failed", ln)]
    return next(iter((worst or telling)[-1:]), "")[:240]


def ask(args: list[str], env: dict, cwd: str | None, info: dict, where: str = "") -> dict:
    """Run the helper; the ``status`` it answers with. Raises LoginProblem."""
    name, person = _name(args), person_there()
    path = args[0] if os.path.dirname(args[0]) else programs.find(args[0], env.get("PATH"))
    if path and os.path.dirname(args[0]) and not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)  # beside the kubeconfig, as kubectl reads it
    if not path or not (os.path.isfile(path) or shutil.which(path)):
        how = KNOWN.get(name, ("",))[0] or f"Install {args[0]}, or correct its path in the kubeconfig"
        raise LoginProblem(f"The kubeconfig logs in with {args[0]}, which is not installed on this machine.",
                           f"{how}, then run this again.")
    env = {**env, "KUBERNETES_EXEC_INFO": json.dumps({**info, "spec": {**(info.get("spec") or {}), "interactive": person}})}
    try:
        process = subprocess.Popen([shutil.which(path) or path, *args[1:]], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=sys.stdin if person else subprocess.DEVNULL)
    except OSError as exc:
        raise LoginProblem(f"The kubeconfig logs in with {args[0]}, which could not be started: {exc.strerror or exc}.",
                           "Check that it runs in this terminal, then run this again.") from None
    out, err, shown = [], [], threading.Event()

    def read(stream, into: list[bytes]) -> None:
        while chunk := stream.read1(4096):
            into.append(chunk)
            if stream is process.stderr and shown.is_set():
                _show(chunk)

    readers = [threading.Thread(target=read, args=(process.stdout, out), daemon=True),
               threading.Thread(target=read, args=(process.stderr, err), daemon=True)]
    for r in readers:
        r.start()
    started, patience = time.monotonic(), PATIENCE if person else getattr(_HERE, "patience", None) or PATIENCE_ALONE
    while process.poll() is None and (waited := time.monotonic() - started) < patience:
        if person and waited > SHOW_AFTER and not shown.is_set():
            shown.set()
            _show(f"\n{name} is logging you in{f' to {where}' if where else ''}:\n".encode() + b"".join(err))
        time.sleep(0.02)
    waiting = process.poll() is None
    if waiting:
        programs.stop(process)
    for r in readers:
        r.join(1)
    text = b"".join(err).decode("utf-8", "replace")
    if waiting:
        asked = f" It says: {_said(text)}" if _said(text) else ""
        raise LoginProblem(f"{name}, which logs you in to the cluster, was still waiting after {patience:.0f} seconds.{asked}",
                           _again(name, args, env))
    if process.returncode != 0:
        why = _said(text) or f"it ended with code {process.returncode} and no message"
        raise LoginProblem(f"Logging in to the cluster failed. {name} says: {why.rstrip('.')}.", _again(name, args, env))
    try:
        status = json.loads(b"".join(out))["status"]
        if not (status.get("token") or status.get("clientCertificateData")):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise LoginProblem(f"{name}, which logs you in to the cluster, gave no login.", _again(name, args, env)) from None
    return status


def _show(data: bytes) -> None:
    # Windows programs end a line with \r\n; a screen that is being redrawn takes the \r as "start this line again"
    sys.stderr.write(data.decode("utf-8", "replace").replace("\r", ""))
    sys.stderr.flush()


def _ends(status: dict) -> float:
    """Until when a login may be used again."""
    from .casualties import ts

    end = ts(status.get("expirationTimestamp"))
    return time.time() + KEEP_WITHOUT_END if end is None else end - EARLY


def install() -> None:
    """Have the client library use ``ask`` for every kubeconfig with a login helper."""
    from kubernetes.config import exec_provider

    if getattr(exec_provider.ExecProvider.run, "sniffdog", False):
        return

    def run(self, previous_response=None) -> dict:
        info: dict = {"apiVersion": self.api_version, "kind": "ExecCredential", "spec": {}}
        if self.cluster:
            cluster = dict(self.cluster.value)
            for extension in cluster.get("extensions") or []:
                if extension.get("name") == "client.authentication.k8s.io/exec":
                    cluster["config"] = extension.get("extension")
            info["spec"]["cluster"] = cluster
        own = {k: v for k, v in self.env.items() if os.environ.get(k) != v}
        key = json.dumps([self.args, own, self.cwd, info], sort_keys=True, default=str)
        with _LOCKS.setdefault(key, threading.Lock()):
            hit = _KEPT.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            _RUNNING.append(name := _name(self.args))
            try:
                with _FEW if getattr(_HERE, "patience", None) else contextlib.nullcontext():
                    status = ask(self.args, self.env, self.cwd, info)
            except LoginProblem as problem:
                raise Refused(problem) from None
            finally:
                _RUNNING.remove(name)
            _KEPT[key] = (_ends(status), status)
            return status

    run.sniffdog = True
    exec_provider.ExecProvider.run = run
