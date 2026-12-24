"""GitOps: a fix proven in the cluster becomes a pull request, so Git stays the source of truth.

The classic failure: an on-call engineer patches a Deployment, Argo CD's self-heal reverts it a few
minutes later, or the next sync silently undoes it. Sniffdog closes that loop:

1. Before promoting a fix to the real workload, have Argo CD leave that workload alone while it is tested,
   and afterwards only the tested fields, for a limited time (``ignoreDifferences`` of the Application).
   Everything else of it stays under Argo CD's care. (Until version 0.4 self-heal was turned off instead. That did not hold: Argo CD
   still applies the next commit on the branch it follows, whoever makes it and for whatever application.)
2. When the fix is confirmed, write the **live, verified** values (replicas, memory limit) into the
   repo file that defines the workload: a Helm values file or a plain manifest, edited in place
   with comments and formatting preserved. Open a PR whose body is the fix receipt and its hash.
3. Refuted, rolled back or cut off: the rule goes at once (Git already has the original values).
4. ``sync()``: once the change is merged and Argo CD is at that commit, the rule goes, and nothing moves.
   A pull request closed without merging ends it as well, with a warning that Argo CD now reverts the live
   change. Without a token for the hosting service Git itself says which of the two it was: the change is
   in the base branch, or its branch is gone.
5. If nobody ever comes back, the rule ends by itself: hours after a test, a week after a proven fix. The
   pull request says until when.

Flux writes what is in Git again at every interval, with no such rule, so a change to a workload of a
Kustomization is refused beforehand.

Restarts are not declarative, so they need no PR. Configure with ``.sniffdog/gitops.yaml``::

    repo: https://github.com/acme/deploy.git     # or a local path (tests, mirrors)
    base_branch: main
    workloads:
      shop/checkout-api:
        file: apps/checkout/values-prod.yaml
        format: helm-values                      # replicas: replicaCount, memory: resources.limits.memory
      shop/*:
        file: k8s/shop/{deployment}.yaml
        format: manifest
"""

from __future__ import annotations

import asyncio
import fnmatch
import io
import json
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from . import kinds, programs
from .contract import ActionKind, Evidence, FixContract, Outcome
from .quoted import code, quiet, words
from .wording import moved_by_itself

logger = logging.getLogger(__name__)

HOLDS = "sniffdog.io/leaves-alone"  # on an Application: which fixes, and as a label, that there are any
PAUSE_ANNOTATION = "sniffdog.io/paused-self-heal"  # self-heal was turned off for this fix, until version 0.4
TRACKING = "argocd.argoproj.io/tracking-id"
RESPECT = "RespectIgnoreDifferences=true"
WHILE_TESTED, UNTIL_MERGED = 6 * 3600.0, 7 * 86400.0  # how long the values are left alone at most
PATIENCE = 60.0  # after a merge: so long Argo CD gets to look into Git


# ── configuration ───────────────────────────────────────────────────────────

@dataclass
class WorkloadSource:
    file: str
    format: str = "manifest"  # manifest | helm-values
    replicas_path: str = "replicaCount"  # helm-values only
    memory_path: str = "resources.limits.memory"  # helm-values only
    container: str | None = None  # helm-values: whose values these are, when the workload has several containers
    paths: dict[str, str] = field(default_factory=dict)  # helm-values: where image / env / resources live


@dataclass
class GitOpsConfig:
    repo: str
    base_branch: str = "main"
    workloads: dict[str, WorkloadSource] = field(default_factory=dict)
    author: str = "Sniffdog <sniffdog@users.noreply.github.com>"

    @classmethod
    def load(cls, path: str | os.PathLike) -> "GitOpsConfig":
        from ruamel.yaml import YAML

        data = YAML(typ="safe").load(Path(path).read_text(encoding="utf-8")) or {}
        workloads = {k: WorkloadSource(**v) for k, v in (data.get("workloads") or {}).items()}
        # the file comes with the folder Sniffdog is started in: nothing in it may be read as an option of git, or lead out of the clone
        for what, said in (("repo", data["repo"]), ("base_branch", data.get("base_branch", "main"))):
            if str(said).startswith("-"):
                raise ValueError(f"{path}: {what} can't be {said!r}")
        if wrong := next((w.file for w in workloads.values() if ".." in Path(w.file).parts or Path(w.file).is_absolute() or w.file.startswith("/")), None):
            raise ValueError(f"{path}: {wrong!r} has to be a file inside the repository")
        return cls(repo=data["repo"], base_branch=data.get("base_branch", "main"), workloads=workloads,
                   author=data.get("author", cls.author))

    @classmethod
    def from_env(cls) -> "GitOpsConfig | None":
        path = os.getenv("SNIFFDOG_GITOPS_CONFIG") or ".sniffdog/gitops.yaml"
        return cls.load(path) if Path(path).exists() else None

    def source_for(self, namespace: str, deployment: str) -> WorkloadSource | None:
        """Most specific match wins: ns/name, then ns/*, then name, then glob patterns (shop/checkout-*). A StatefulSet or
        DaemonSet is found with its kind (shop/statefulset/db) or without it."""
        kind, name = kinds.split(deployment)
        exact = (f"{namespace}/{deployment}", f"{namespace}/{name}", f"{namespace}/*", deployment, name)
        key = next((k for k in exact if k in self.workloads), None) or next(
            (k for k in self.workloads if fnmatch.fnmatch(f"{namespace}/{name}", k)), None)
        if key is None:
            return None
        src = self.workloads[key]
        return WorkloadSource(**{**src.__dict__, "file": src.file.format(namespace=namespace, deployment=name, name=name,
                                                                         kind=kind)})


# ── what to persist ─────────────────────────────────────────────────────────

@dataclass
class Change:
    field: str  # replicas | memory_limit | container
    value: Any
    container: str | None = None  # the one it was tested on
    alone: bool | None = None  # whether that is the workload's only container; None when nobody looked


def changes_for(contract: FixContract, live: dict) -> list[Change]:
    """The declarative fields this fix touched, at their *live, verified* values.

    ``live`` is the executor's snapshot of the workload after the verdict: {"replicas": n,
    "memory_limits": {container: "640Mi"}} (Kubernetes) or {"replicas": n, "memory_mb": n} (simulated).
    """
    several = len(live.get("memory_limits") or (live.get("pod_spec") or {}).get("containers") or [])
    alone = several == 1 if several else None
    out: list[Change] = []
    for a in contract.actions:
        if a.kind is ActionKind.SCALE_DEPLOYMENT and live.get("replicas") is not None:
            out.append(Change("replicas", int(live["replicas"])))
        elif a.kind is ActionKind.PATCH_MEMORY_LIMIT:
            limits = live.get("memory_limits") or ({"app": f"{live['memory_mb']}Mi"} if "memory_mb" in live else {})
            container = a.params.get("container") or next(iter(limits), None)
            if container and limits.get(container):
                out.append(Change("memory_limit", limits[container], str(container), alone))
        elif a.kind is ActionKind.PATCH_CONTAINER and a.container_patch is not None:
            out.append(Change("container", a.container_patch, a.container_patch.container, alone))
    return out  # restarts are not declarative: nothing to persist


def _never_in_git(diffs: list[dict]) -> str:
    """The names of what a fix added. Argo CD does not take off a workload what Git never put there."""
    return ", ".join(str(d["path"]).rsplit(".", 1)[-1] for d in diffs if d.get("old") is None)


def unwritable(contract: FixContract) -> bool:
    """Whether the fix changes something ``changes_for`` cannot express in the repository."""
    plain = (ActionKind.RESTART_DEPLOYMENT, ActionKind.SCALE_DEPLOYMENT, ActionKind.PATCH_MEMORY_LIMIT,
             ActionKind.PATCH_CONTAINER, ActionKind.NOTIFY, ActionKind.MANUAL)
    return any(a.kind not in plain or (a.container_patch is not None and a.container_patch.beyond_git)
               for a in contract.actions)


# ── editing files without destroying them ───────────────────────────────────

def _yaml():
    from ruamel.yaml import YAML

    y = YAML()  # round-trip: comments, ordering, quoting and anchors survive
    y.preserve_quotes = True
    y.width = 4096
    return y


def _set_path(node, dotted: str, value) -> Any:
    keys = dotted.split(".")
    for k in keys[:-1]:
        if k not in node or node[k] is None:
            node[k] = {}
        node = node[k]
    old = node.get(keys[-1])
    node[keys[-1]] = value
    return old


def _the_tested_one(source: WorkloadSource, ch: Change) -> None:
    """A values file describes one container. Raise rather than give it what was tested on another one."""
    if source.container and ch.container and source.container != ch.container:
        raise ValueError(f"not written to Git: this was tested on the container {ch.container}, and {source.file} holds the values of "
                         f"{source.container} (container in .sniffdog/gitops.yaml)")
    if ch.alone is False and not source.container:
        raise ValueError(f"not written to Git: the workload has several containers and this was tested on {ch.container}; say whose values "
                         f"{source.file} holds (container: <name> in .sniffdog/gitops.yaml)")


def patch_document(text: str, source: WorkloadSource, deployment: str, changes: list[Change]) -> tuple[str, list[dict]]:
    """(new text, [{field, old, new}]) with formatting preserved; unchanged text when nothing differs."""
    y = _yaml()
    diffs: list[dict] = []
    if source.format == "helm-values":
        doc = y.load(text) or {}
        for ch in changes:
            if ch.field != "replicas":
                _the_tested_one(source, ch)
            if ch.field == "container":
                diffs += _helm_container(doc, source, ch.value)
                continue
            path = source.replicas_path if ch.field == "replicas" else source.memory_path
            old = _set_path(doc, path, ch.value)
            if str(old) != str(ch.value):
                diffs.append({"field": ch.field, "path": path, "old": old, "new": ch.value})
        docs = [doc]
    elif source.format == "manifest":
        docs = list(y.load_all(text))
        kind, deployment = kinds.split(deployment)
        target = next((d for d in docs if isinstance(d, dict) and d.get("kind") == kinds.KINDS[kind]
                       and (d.get("metadata") or {}).get("name") == deployment), None)
        if target is None:
            raise ValueError(f"no {kinds.KINDS[kind]} named {deployment!r} in {source.file}")
        for ch in changes:
            c = {}
            if ch.field != "replicas":
                name = ch.container or source.container
                c = next((c for c in target["spec"]["template"]["spec"]["containers"] if c.get("name") == name), None)
                if c is None:
                    raise ValueError(f"no container {name!r} in {deployment} in {source.file}")
            if ch.field == "container":
                diffs += _manifest_container(c, ch.value)
                continue
            if ch.field == "replicas":
                old = target["spec"].get("replicas")
                target["spec"]["replicas"] = ch.value
                path = "spec.replicas"
            else:
                old = _set_path(c, "resources.limits.memory", ch.value)
                path = f"containers[{c.get('name')}].resources.limits.memory"
            if str(old) != str(ch.value):
                diffs.append({"field": ch.field, "path": path, "old": old, "new": ch.value})
    else:
        raise ValueError(f"unsupported format {source.format!r} (use manifest or helm-values)")
    if not diffs:
        return text, []
    buf = io.StringIO()
    if source.format == "manifest" and len(docs) > 1:
        y.explicit_start = text.lstrip().startswith("---")
        y.dump_all(docs, buf)
    else:
        y.dump(docs[0], buf)
    return buf.getvalue(), diffs


def _env_edit(env, patch_env: dict, prefix: str) -> tuple[Any, list[dict]]:
    """Apply env changes to a list of {name, value} or to a map, in place; returns (env, diffs)."""
    diffs = []
    if env is None:
        env = []
    for key, value in patch_env.items():
        if isinstance(env, list):
            old = next((e.get("value") for e in env if isinstance(e, dict) and e.get("name") == key), None)
            env[:] = [e for e in env if not (isinstance(e, dict) and e.get("name") == key)]
            if value is not None:
                env.append({"name": key, "value": value})
        else:
            old = env.get(key)
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        if str(old) != str(value):
            diffs.append({"field": "env", "path": f"{prefix}.{key}", "old": old, "new": value})
    return env, diffs


def _manifest_container(c, patch) -> list[dict]:
    name, diffs = c.get("name"), []
    if patch.image and c.get("image") != patch.image:
        diffs.append({"field": "image", "path": f"containers[{name}].image", "old": c.get("image"), "new": patch.image})
        c["image"] = patch.image
    if patch.env:
        env, d = _env_edit(c.get("env"), patch.env, f"containers[{name}].env")
        c["env"] = env
        diffs += d
    for section, values in patch.resources.items():
        for res, qty in values.items():
            old = _set_path(c, f"resources.{section}.{res}", qty)
            if str(old) != str(qty):
                diffs.append({"field": "resources", "path": f"containers[{name}].resources.{section}.{res}",
                              "old": old, "new": qty})
    return diffs


def _helm_path(source: WorkloadSource, key: str) -> str:
    path = source.paths.get(key)
    if not path:
        raise ValueError(f"not written to Git: add paths.{key} to .sniffdog/gitops.yaml for {source.file} "
                         f"(where this chart keeps the container's {key})")
    return path


def _get_path(node, dotted: str):
    for k in dotted.split("."):
        if not isinstance(node, dict) or k not in node:
            return None
        node = node[k]
    return node


def _helm_container(doc, source: WorkloadSource, patch) -> list[dict]:
    diffs = []
    if patch.image:
        path = _helm_path(source, "image")
        value = patch.image
        if path.endswith(".tag"):  # charts that split repository and tag get only the tag
            tail = patch.image.rsplit("/", 1)[-1]
            value = tail.split(":", 1)[1] if ":" in tail else "latest"
        old = _set_path(doc, path, value)
        if str(old) != str(value):
            diffs.append({"field": "image", "path": path, "old": old, "new": value})
    if patch.env:
        path = _helm_path(source, "env")
        env, d = _env_edit(_get_path(doc, path), patch.env, path)
        _set_path(doc, path, env)
        diffs += d
    if any(patch.resources.values()):
        base = _helm_path(source, "resources")
        for section, values in patch.resources.items():
            for res, qty in values.items():
                old = _set_path(doc, f"{base}.{section}.{res}", qty)
                if str(old) != str(qty):
                    diffs.append({"field": "resources", "path": f"{base}.{section}.{res}", "old": old, "new": qty})
    return diffs


# ── git and pull requests ───────────────────────────────────────────────────

class TreeLimit(RuntimeError):
    """Too many fixes have open git trees at once."""


class GitRepo:
    """One clone per GitOps repo under SNIFFDOG_HOME/gitops, and one ``git worktree`` per fix beside it.

    Each fix's change lives on its own branch (``sniffdog/fix/<contract>``) in its own folder, so fixes
    never share a checkout and can be prepared in parallel. Nothing is pushed until a fix is proven.
    """

    def __init__(self, url: str, workdir: str | os.PathLike) -> None:
        self.url, self.dir = url, Path(workdir)
        self.trees = self.dir.parent / f"{self.dir.name}.trees"

    def git(self, *args: str, cwd: Path | None = None) -> str:
        r = subprocess.run([programs.find("git") or "git", *args], cwd=cwd or self.dir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
        return r.stdout.strip()

    @staticmethod
    def branch(contract_id: str) -> str:
        return f"sniffdog/fix/{contract_id}"

    def tree_path(self, contract_id: str) -> Path:
        return self.trees / contract_id

    def _ensure_clone(self, base: str) -> None:
        if not (self.dir / ".git").exists():
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run([programs.find("git") or "git", "clone", "--quiet", "--", self.url, str(self.dir)], check=True, capture_output=True)
        self.git("fetch", "--quiet", "origin", base)

    def tree(self, contract_id: str, base: str) -> Path:
        """This fix's own worktree on its own branch, from ``origin/<base>`` (reused if it exists)."""
        path = self.tree_path(contract_id)
        if path.exists():
            return path
        self._ensure_clone(base)
        limit = max(1, int(os.getenv("SNIFFDOG_GITOPS_MAX_TREES", "20")))
        existing = [p for p in self.trees.iterdir() if p.is_dir()] if self.trees.exists() else []
        if len(existing) >= limit:
            raise TreeLimit(f"{len(existing)} fixes already have git trees (SNIFFDOG_GITOPS_MAX_TREES={limit}); "
                            "merge or close their pull requests first")
        self.trees.mkdir(parents=True, exist_ok=True)
        self.git("worktree", "add", "--quiet", "-B", self.branch(contract_id), str(path), f"origin/{base}")
        return path

    def drop(self, contract_id: str) -> None:
        """Remove the fix's tree and local branch: a fix that was not kept leaves nothing behind."""
        path = self.tree_path(contract_id)
        if path.exists():
            try:
                self.git("worktree", "remove", "--force", str(path))
            except RuntimeError:
                shutil.rmtree(path, ignore_errors=True)
                self.git("worktree", "prune")
        if (self.dir / ".git").exists():
            try:
                self.git("branch", "-D", self.branch(contract_id))
            except RuntimeError:
                pass  # never created, or already gone

    def prune(self) -> list[str]:
        """Forget trees whose folders are gone; returns the trees that remain."""
        if (self.dir / ".git").exists():
            self.git("worktree", "prune")
        return sorted(p.name for p in self.trees.iterdir() if p.is_dir()) if self.trees.exists() else []

    def commit_in(self, contract_id: str, files: list[str], message: str, author: str,
                  trailers: dict[str, str]) -> str:
        path = self.tree_path(contract_id)
        self.git("add", *files, cwd=path)
        body = message + "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
        self.git("-c", f"user.name={author.split(' <')[0]}", "-c", f"user.email={author.split('<')[-1].rstrip('>')}",
                 "commit", "--quiet", "-m", body, cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path)

    def add_trailers(self, contract_id: str, trailers: dict[str, str]) -> str:
        """Amend the fix's commit with more trailers (verdict, receipt) before it is pushed."""
        path = self.tree_path(contract_id)
        msg = self.git("log", "-1", "--format=%B", cwd=path)
        lines = [ln for ln in msg.splitlines() if ln.split(":", 1)[0] not in trailers]
        body = "\n".join(lines).rstrip() + "\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
        # the commit's own author signs the amendment: a server or CI runner often has no git identity
        name, email = self.git("log", "-1", "--format=%an%n%ae", cwd=path).splitlines()[:2]
        self.git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "--quiet", "--amend", "-m", body,
                 cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path)

    def text_at(self, revision: str, file: str) -> str | None:
        """A file as it is at a commit, or None."""
        try:
            return self.git("show", f"{revision}:{file}") + "\n"
        except RuntimeError:
            return None

    def look(self, base: str) -> None:
        """Bring what Git says up to date."""
        self._ensure_clone(base)

    def still_pushed(self, contract_id: str) -> bool:
        return bool(self.git("ls-remote", "origin", f"refs/heads/{self.branch(contract_id)}"))

    def push(self, contract_id: str) -> None:
        self.git("push", "--quiet", "--force-with-lease", "-u", "origin", self.branch(contract_id),
                 cwd=self.tree_path(contract_id))

    def diff(self, contract_id: str) -> str:
        return self.git("show", "--format=", "HEAD", cwd=self.tree_path(contract_id))


class PullRequests:
    """No hosting API configured: the branch is pushed and the PR is opened by a person."""

    name = "none"

    def open(self, repo_url: str, branch: str, base: str, title: str, body: str) -> dict:
        return {"url": None, "number": None, "state": "branch_pushed", "branch": branch,
                "note": f"branch {branch} pushed; open a pull request into {base}"}

    def state(self, pr: dict) -> str:
        return pr.get("state", "branch_pushed")


class GitHubPRs(PullRequests):
    name = "github"

    def __init__(self, token: str, api: str = "https://api.github.com",
                 transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(base_url=api, timeout=20, transport=transport, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})

    @staticmethod
    def slug(repo_url: str) -> str:
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", repo_url)
        if not m:
            raise ValueError(f"not a GitHub repository URL: {repo_url}")
        return m.group(1)

    def open(self, repo_url: str, branch: str, base: str, title: str, body: str) -> dict:
        slug = self.slug(repo_url)
        r = self._http.post(f"/repos/{slug}/pulls", json={"title": title, "head": branch, "base": base, "body": body})
        if r.status_code == 422 and "already exists" in r.text:  # re-run of the same fix: reuse the PR
            existing = self._http.get(f"/repos/{slug}/pulls",
                                      params={"head": f"{slug.split('/')[0]}:{branch}", "state": "open"}).json()
            if existing:
                return self._view(existing[0], slug)
        r.raise_for_status()
        pr = self._view(r.json(), slug)
        self._http.post(f"/repos/{slug}/issues/{pr['number']}/labels", json={"labels": ["sniffdog"]})
        return pr

    def state(self, pr: dict) -> str:
        r = self._http.get(f"/repos/{pr['repo']}/pulls/{pr['number']}")
        r.raise_for_status()
        data = r.json()
        return "merged" if data.get("merged") else data.get("state", "open")

    @staticmethod
    def _view(data: dict, slug: str) -> dict:
        return {"url": data["html_url"], "number": data["number"], "state": "open", "repo": slug,
                "branch": data["head"]["ref"]}


# ── Argo CD ─────────────────────────────────────────────────────────────────

class CannotHold(RuntimeError):
    """Argo CD can't be asked to leave this change alone; the words say why, and what to do."""


def _utc(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _day(stamp: str) -> str:
    """"2026-12-31T10:00Z" as a person writes it: "31 December, 10:00 UTC"."""
    try:
        at = datetime.strptime(stamp, "%Y-%m-%dT%H:%MZ")
    except ValueError:
        return stamp
    return f"{at.day} {at:%B}, {at:%H:%M} UTC"


def leave_alone(contract: FixContract, container: str | None, until: float) -> list[str]:
    """The fields this fix changed, as jq that Argo CD takes out of Git's version and out of the live one before it compares or
    syncs them: until then the live value counts. A rule that knows when it ends needs nobody who comes back to take it away.
    ``container``: whose memory limit it was, where the fix doesn't say. (Never by value, such as "512Mi or 640Mi": with a third
    value on one side only that side loses the field, and a sync then takes the limit off the workload; seen on Argo CD 3.6.)"""
    now, out = f"now < {int(until)}", []
    for a in contract.actions:
        if a.kind is ActionKind.SCALE_DEPLOYMENT:
            out.append(f".spec.replicas | select({now})")
            continue
        patch = a.container_patch if a.kind is ActionKind.PATCH_CONTAINER else None
        if patch is None and a.kind is not ActionKind.PATCH_MEMORY_LIMIT:
            continue
        name = patch.container if patch else a.params.get("container") or container
        box = ".spec.template.spec.containers[]?" + (f" | select(.name == {json.dumps(name)})" if name else "")
        if patch and patch.image:
            out.append(f"{box} | .image | select({now})")
        if patch and patch.env:
            out += [f"{box} | .env[]? | select(.name == {json.dumps(key)} and {now})" for key in patch.env]
            out.append(f"{box} | .env | select({now} and . != null and length == 0)")  # an empty list is not the same as none
        for section, values in (patch.resources if patch else {"limits": {"memory": None}}).items():
            if values:
                out += [f"{box} | .resources.{section}[{json.dumps(res)}] | select({now})" for res in values]
                out.append(f"{box} | .resources.{section} | select({now} and . != null and length == 0)")
    return out


def while_tested(contract: FixContract, container: str | None, kind: str, until: float) -> list[str]:
    """The same for the time of the test, and what keeps the change on some of its pods where that is how it is tested. No more than
    that: a hotfix that somebody merges meanwhile still arrives, and is worth more than our test."""
    from .parts import holding

    return [*leave_alone(contract, container, until), *(f".spec.{name} | select(now < {int(until)})" for name in holding(kind))]


class ArgoCD:
    """Has Argo CD leave the tested fields of one workload alone while the change is not in Git. Nothing is switched off: automatic
    syncs and self-heal go on for everything else, so other people's changes to the application still arrive. The rule stands in
    the Application itself (``ignoreDifferences``, respected by syncs too), where anybody can see it, and ends by itself."""

    group, version, plural = "argoproj.io", "v1alpha1", "applications"

    def __init__(self, custom_api, apps_api, namespace: str = "argocd") -> None:
        self._custom, self._apps, self.namespace = custom_api, apps_api, namespace

    def by_its_clock(self, at: float) -> float:
        """A moment of this machine's clock, by the cluster's: a rule ends by that one."""
        from . import undo

        return undo.in_cluster_time(getattr(self._custom, "api_client", None), at)

    def _marks(self, namespace: str, deployment: str) -> tuple[dict, dict]:
        """(labels, annotations) of the workload."""
        kind, name = kinds.split(deployment)
        dep = getattr(self._apps, kinds.READ[kind])(name, namespace)
        meta = dep["metadata"] if isinstance(dep, dict) else {"annotations": dep.metadata.annotations, "labels": dep.metadata.labels}
        return meta.get("labels") or {}, meta.get("annotations") or {}

    def find_app(self, namespace: str, deployment: str) -> str | None:
        kind, name = kinds.split(deployment)
        return self.app_of(*self._marks(namespace, deployment), (kinds.KINDS[kind], namespace, name))

    def app_of(self, labels: dict, notes: dict, what: tuple[str, str, str] | None = None) -> str | None:
        """The Application that something with these labels and annotations belongs to, or None. ``what``: its (kind, namespace, name)."""
        noted = (notes.get(TRACKING) or "").split(":", 1)[0]  # annotation tracking: "<app>:<group>/<kind>:<ns>/<name>"
        if noted and what is None:
            return noted
        app = noted or labels.get("app.kubernetes.io/instance")  # label tracking; but every Helm release writes this label too
        found = self._read(app) if app else None
        if found is None:
            return noted or None  # asking that one for anything says that it isn't there
        its = (found.get("status") or {}).get("resources") or []  # so an application that only has the same name is not taken for the owner
        return app if not its or what is None or any((r.get("kind"), r.get("namespace") or what[1], r.get("name")) == what for r in its) else None

    def flux(self, namespace: str, deployment: str) -> str | None:
        """The Flux Kustomization that writes this workload as it is in Git at every interval, or None. (What a HelmRelease made,
        Flux touches again when Git changes, or where somebody turned its drift detection on.)"""
        return self.flux_of(*self._marks(namespace, deployment))

    @staticmethod
    def flux_of(labels: dict, notes: dict) -> str | None:
        name = labels.get("kustomize.toolkit.fluxcd.io/name")
        if not name or notes.get("kustomize.toolkit.fluxcd.io/reconcile") == "disabled":
            return None
        return f"{labels.get('kustomize.toolkit.fluxcd.io/namespace', 'flux-system')}/{name}"

    def _at(self, app: str) -> tuple[str, str]:
        """(namespace, name). An Application outside of Argo CD's own namespace is tracked as <namespace>_<name>."""
        space, _, name = app.rpartition("_")
        return space or self.namespace, name

    def _get(self, app: str, plural: str = "") -> dict:
        space, name = self._at(app)
        return self._custom.get_namespaced_custom_object(self.group, self.version, space, plural or self.plural, name)

    def _read(self, app: str, plural: str = "") -> dict | None:
        """The same, or None when there is none."""
        try:
            return self._get(app, plural)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 404:
                return None
            raise

    def _patch(self, app: str, body: dict) -> bool:
        """False when somebody else changed the Application in this very moment."""
        space, name = self._at(app)
        try:
            self._custom.patch_namespaced_custom_object(self.group, self.version, space, self.plural, name, body)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 409:
                return False
            raise
        return True

    @staticmethod
    def holds(app: dict) -> dict[str, dict]:
        """{fix: {"what": "shop/web", "until": "2026-12-31T10:00Z", "rule": ...}} of the fixes whose values it leaves alone."""
        try:
            said = json.loads(((app.get("metadata") or {}).get("annotations") or {}).get(HOLDS) or "{}")
        except ValueError:
            return {}
        return {k: v for k, v in said.items() if isinstance(v, dict)}

    def _write(self, app: str, now: dict, held: dict[str, dict]) -> bool:
        spec, before = now.get("spec") or {}, self.holds(now)
        ours, asked = [_bare(h.get("rule") or {}) for h in before.values()], any(h.get("asked") for h in before.values())
        options = [str(x) for x in (spec.get("syncPolicy") or {}).get("syncOptions") or []]
        if held and RESPECT not in options:
            options, asked = [*options, RESPECT], True
        elif not held and asked:  # it was us who wanted it
            options = [x for x in options if x != RESPECT]
        for h in held.values():
            h["asked"] = asked
        rules = [r for r in spec.get("ignoreDifferences") or [] if _bare(r) not in ours] + [h["rule"] for h in held.values()]
        meta: dict = {"annotations": {HOLDS: json.dumps(held) if held else None}, "labels": {HOLDS: "yes" if held else None}}
        if version := (now.get("metadata") or {}).get("resourceVersion"):
            meta["resourceVersion"] = version
        return self._patch(app, {"metadata": meta, "spec": {
            "ignoreDifferences": rules or None, **({"syncPolicy": {"syncOptions": options or None}} if spec.get("syncPolicy") or options else {})}})

    def lasts(self, app: str) -> None:
        """Raise ``CannotHold`` when something would take a rule on this Application away again within minutes."""
        self._lasting(app, self._read(app) or {})

    def _lasting(self, app: str, now: dict) -> None:
        """An Application can itself be made from Git."""
        def lets(rules: Any) -> bool:
            said = str([(r.get("jsonPointers"), r.get("jqPathExpressions")) for r in rules or []])
            return "ignoreDifferences" in said and "syncPolicy" in said

        meta, (space, name) = now.get("metadata") or {}, self._at(app)
        made_by = next((o.get("name") for o in meta.get("ownerReferences") or [] if o.get("kind") == "ApplicationSet"), None)
        if made_by:
            made = (self._read(f"{space}_{made_by}", "applicationsets") or {}).get("spec") or {}
            if (made.get("syncPolicy") or {}).get("applicationsSync") not in ("create-only", "create-delete") and not lets(
                    made.get("ignoreApplicationDifferences")):
                raise CannotHold(f"its application {name} comes from the ApplicationSet {made_by}, which writes the application again as it "
                                 "wants it. Make the change in the repository")
        up = (meta.get("annotations") or {}).get(TRACKING, "").split(":", 1)[0] or (meta.get("labels") or {}).get("app.kubernetes.io/instance")
        parent = ((self._read(up if "_" in up else f"{space}_{up}") or {}).get("spec") or {}) if up and up != name else {}
        if ((parent.get("syncPolicy") or {}).get("automated") or {}).get("selfHeal") and not lets(parent.get("ignoreDifferences")):
            raise CannotHold(f"its application {name} is itself kept as it is in Git, by the application {up}. Make the change in the "
                             "repository")

    def hold(self, app: str, fix: str, namespace: str, deployment: str, expressions: list[str], until: float) -> str:
        """Have these values left alone for this fix until then. Again is fine: the newest rule counts. Says what else that does."""
        kind, name = kinds.split(deployment)
        return self.hold_rules(app, {fix: (f"{namespace}/{deployment}", {
            "group": "apps", "kind": kinds.KINDS[kind], "name": name, "namespace": namespace, "jqPathExpressions": expressions})}, until)

    def hold_rules(self, app: str, rules: dict[str, tuple[str, dict]], until: float) -> str:
        """The same for any objects of one Application: {whose it is: (what, the entry of ``ignoreDifferences``)}."""
        for _ in range(5):
            now = self._read(app)
            if now is None:
                raise CannotHold(f"there is no application {app} to be read")
            held = self.holds(now)
            if not held:
                self._lasting(app, now)
            held |= {whose: {"what": what, "until": _utc(until), "rule": rule} for whose, (what, rule) in rules.items()}
            if self._write(app, now, held):
                there = [_bare(r) for r in ((self._read(app) or {}).get("spec") or {}).get("ignoreDifferences") or []]
                if any(_bare(rule) not in there for _, rule in rules.values()):
                    raise CannotHold("this Argo CD doesn't take rules for single values: it needs version 2.3 or newer")
                return self._also(app, now, held)
        raise CannotHold(f"its application {app} is being changed by something else all the time")

    def _also(self, app: str, before: dict, held: dict[str, dict]) -> str:
        """That a sync respects such rules is a switch of the whole application. Where it was off, and somebody has rules of their own
        there, those count in a sync as well for as long as ours stand."""
        ours = [_bare(h.get("rule") or {}) for h in [*self.holds(before).values(), *held.values()]]
        theirs = [r for r in (before.get("spec") or {}).get("ignoreDifferences") or [] if _bare(r) not in ours]
        if not theirs or not any(h.get("asked") for h in held.values()):
            return ""
        return f"So long, a sync of {self._at(app)[1]} also leaves alone what the application's own ignoreDifferences name"

    def release(self, app: str, *fixes: str) -> bool:
        """End it: from now on Argo CD keeps these values as they are in Git again. False when there was nothing to end."""
        for _ in range(5):
            now = self._read(app)
            if now is None:  # the application itself is gone
                return False
            held, notes = self.holds(now), (now.get("metadata") or {}).get("annotations") or {}
            if notes.get(PAUSE_ANNOTATION) in fixes:
                automated = ((now.get("spec") or {}).get("syncPolicy") or {}).get("automated")
                return self._patch(app, {"metadata": {"annotations": {PAUSE_ANNOTATION: None}}, **(
                    {"spec": {"syncPolicy": {"automated": {"selfHeal": True}}}} if automated is not None else {})})
            if not [held.pop(fix) for fix in fixes if fix in held]:
                return False
            if self._write(app, now, held):
                return True
        raise RuntimeError(f"the application {app} is being changed by something else all the time")

    def revisions(self, app: str) -> list[str]:
        """The commits this application is at, as far as Argo CD has looked."""
        sync = ((self._read(app) or {}).get("status") or {}).get("sync") or {}
        return [r for r in [sync.get("revision"), *(sync.get("revisions") or [])] if r]

    def look_again(self, app: str) -> None:
        """Ask Argo CD to look into Git now instead of at its next round."""
        self._patch(app, {"metadata": {"annotations": {"argocd.argoproj.io/refresh": "normal"}}})

    def held(self) -> list[tuple[str, dict[str, dict]]]:
        """Every Application of Argo CD's namespace with such rules of ours."""
        try:
            found = self._custom.list_namespaced_custom_object(self.group, self.version, self.namespace, self.plural,
                                                               label_selector=f"{HOLDS}=yes")
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "status", None) == 404:  # no Argo CD here
                return []
            raise
        return [(a["metadata"]["name"], self.holds(a)) for a in found.get("items") or []]


class ArgoSelfHeal(ArgoCD):
    """Self-heal off, and on again, for whoever still asks for that. It keeps a change only until the next commit on the branch that
    Argo CD follows, whatever that commit is about: ``hold`` keeps it for as long as it is meant to stay."""

    def pause(self, app: str, contract_id: str) -> bool:
        """True when it was turned off; False when it was not on (nothing to undo later)."""
        if not (((self._get(app).get("spec") or {}).get("syncPolicy") or {}).get("automated") or {}).get("selfHeal"):
            return False
        return self._patch(app, {"metadata": {"annotations": {PAUSE_ANNOTATION: contract_id}},
                                 "spec": {"syncPolicy": {"automated": {"selfHeal": False}}}})

    def resume(self, app: str, contract_id: str) -> bool:
        """Turn it on again, only if *this* contract turned it off (never undo someone else's choice)."""
        return self.release(app, contract_id)


def _bare(rule: dict) -> dict:
    """A rule without its empty fields: Argo CD leaves them out when it writes the application (the group of a ConfigMap)."""
    return {k: v for k, v in rule.items() if v not in (None, "", [], {})}


def still_held(api, namespace: str = "") -> list[str]:
    """A sentence for every tested change that Argo CD still leaves alone, for the first screen. It only reads, asks the cluster
    once, and says nothing where there is no Argo CD or it may not be read."""
    if api is None:
        return []
    from kubernetes import client

    try:
        argo = ArgoCD(client.CustomObjectsApi(api), None, namespace or os.getenv("SNIFFDOG_ARGOCD_NAMESPACE", "argocd"))
        return [f"Argo CD leaves the change to {h.get('what')} alone until {_day(str(h.get('until')))} ({fix.partition(':')[0]})"
                for _, fixes in argo.held() for fix, h in fixes.items()]
    except Exception as exc:  # noqa: BLE001
        logger.info("could not look at Argo CD: %s", exc)
        return []


# ── the harness hook ────────────────────────────────────────────────────────

class GitOpsHook:
    """Plugged into FixHarness.hooks. State lives in fix memory under the attempt's ``gitops`` key."""

    def __init__(self, config: GitOpsConfig, memory, executor, *, prs: PullRequests | None = None,
                 argo: ArgoCD | None = None, workdir: str | os.PathLike | None = None,
                 receipt_fn: Callable[[str], dict] | None = None) -> None:
        self.config, self.memory, self.executor = config, memory, executor
        self.prs = prs or PullRequests()
        self.argo = argo
        home = Path(os.getenv("SNIFFDOG_HOME") or Path.home() / ".sniffdog")
        self.repo = GitRepo(config.repo, workdir or home / "gitops" / re.sub(r"[^A-Za-z0-9._-]+", "_", config.repo)[-80:])
        self.receipt_fn = receipt_fn

    @staticmethod
    def _workload(contract: FixContract):
        a = next((a for a in contract.actions if a.kind is not ActionKind.NOTIFY and a.kind is not ActionKind.MANUAL),
                 None)
        return (a.namespace, a.target, a) if a else (None, None, None)

    def _state(self, cid: str) -> dict:
        att = self.memory.get_attempt(cid)
        return dict((att.detail or {}).get("gitops") or {}) if att else {}

    def _save(self, cid: str, **values) -> dict:
        state = {**self._state(cid), **values}
        self.memory.annotate(cid, "gitops", state)
        return state

    async def _autoscaled(self, contract: FixContract) -> str | None:
        """An autoscaler's number of pods is not Git's to say, and not a fix's. The executor knows whether there is one."""
        look, scale = getattr(self.executor, "scaled_by", None), next((a for a in contract.actions if a.kind is ActionKind.SCALE_DEPLOYMENT), None)
        return await look(scale) if look is not None and scale is not None else None

    async def refuses(self, contract: FixContract) -> str | None:
        """Why this change to the workload itself would not last, or None. It only reads, so it can be asked before anybody says yes
        or waits for a test."""
        ns, dep, _ = self._workload(contract)
        if not dep or self.config.source_for(ns, dep) is None:
            return None
        if unwritable(contract):  # applied over Git's head it would be reverted, or silently drift
            return (f"Git owns {kinds.where(ns, dep)} and Sniffdog cannot write this kind of change into it: make it in the "
                    "repository")
        if why := await self._autoscaled(contract):
            return why
        if self.argo is None:
            return None
        try:
            if by := await asyncio.to_thread(self.argo.flux, ns, dep):
                return (f"Flux writes {kinds.where(ns, dep)} as it is in Git again at every interval (Kustomization {by}), so the change "
                        "would not last: make it in the repository")
            if app := await asyncio.to_thread(self.argo.find_app, ns, dep):
                await asyncio.to_thread(self.argo.lasts, app)
        except CannotHold as exc:
            return f"Argo CD would put a change to {kinds.where(ns, dep)} back: {exc}"
        except Exception as exc:  # noqa: BLE001 - said when the change is about to be made
            logger.info("could not look who keeps %s as it is in Git: %s", kinds.where(ns, dep), exc)
        return None

    async def before_apply(self, contract: FixContract) -> str | None:
        ns, dep, _ = self._workload(contract)
        if not dep or self.config.source_for(ns, dep) is None:
            return None
        if why := await self.refuses(contract):
            return why
        if self.argo is None:
            return None
        try:
            app = await asyncio.to_thread(self.argo.find_app, ns, dep)
            if app is None:
                return None
            until = await asyncio.to_thread(self.argo.by_its_clock, time.time() + WHILE_TESTED)
            rules = while_tested(contract, await self._container(contract), kinds.split(dep)[0], until)
            await asyncio.to_thread(self.argo.hold, app, contract.id, ns, dep, rules, until)
            self._save(contract.id, argo_app=app, held_until=_utc(until))
            return None
        except CannotHold as exc:
            return f"Argo CD would put a change to {kinds.where(ns, dep)} back: {exc}"
        except Exception as exc:
            return (f"could not ask Argo CD to leave the change to {kinds.where(ns, dep)} alone ({exc}); its self-heal would revert it "
                    "mid-verification")

    async def after_verdict(self, contract: FixContract, outcome: Outcome, evidence: Evidence, detail: str):
        ns, dep, action = self._workload(contract)
        source = self.config.source_for(ns, dep) if dep else None
        if source is None:
            return None
        state = self._state(contract.id)
        held = state.get("argo_app") if state.get("held_until") else None
        if outcome is not Outcome.CONFIRMED:
            if held and self._kept(contract.id):  # neither proven nor undone: it goes on rolling out
                until = await self._hold_until_merged(contract, held)
                self._save(contract.id, state="kept", live=self._seen(await self.executor.snapshot(action)))
                return {"type": "gitops", "content": f"the change stays on the workload and is not in Git. Argo CD leaves it alone until {until}"}
            await asyncio.to_thread(self.repo.drop, contract.id)  # a fix that was not kept leaves no tree
            await self._release(contract.id, state)
            return None
        if contract.source == "agent":
            await self._release(contract.id, state)  # some of its own pods had the change for the test, and are back
            # proven on a copy: seal the verdict into its commit, but push only when a person promotes it
            if state.get("branch"):
                await asyncio.to_thread(self.repo.add_trailers, contract.id,
                                        self._verdict_trailers(contract, evidence))
                self._save(contract.id, state="proven")
                return {"type": "gitops", "content": f"proven; {state['branch']} is ready for promotion"}
            return None
        live = await self.executor.snapshot(action)
        changes = changes_for(contract, live)
        if not changes:  # e.g. a restart
            await self._release(contract.id, state)
            self._save(contract.id, state="nothing_to_persist")
            return None
        # what is live now and has to come into Git: with it Git can be asked later whether it did
        self._save(contract.id, live=self._seen(live))
        until = await self._hold_until_merged(contract, held) if held else ""
        try:
            pr = await asyncio.to_thread(self._open_pr, contract, source, dep, changes, evidence, until)
        except Exception as exc:  # noqa: BLE001 - said, or nobody would know that Git still has the old value
            logger.exception("could not write %s into Git", contract.id)
            words = " ".join(str(exc).split())[:300] or type(exc).__name__
            self._save(contract.id, state="not_written", note=words)
            return {"type": "gitops", "content": (words if words.startswith("not written") else f"not written to Git: {words}") + (
                f". Write the change into the repository yourself: Argo CD leaves it alone until {until} and then puts the old value back"
                if until else ". Write the change into the repository yourself, or the next sync from there puts the old value back")}
        self._save(contract.id, **pr)
        said = pr.get("url") or pr.get("note") or pr.get("state")
        if until and pr.get("state") != "no_change":
            said += f". Merge it before {until}: so long Argo CD leaves the change alone"
            if also := self._state(contract.id).get("argo_also"):
                said += f". {also}"
        return {"type": "gitops", "content": said, "pr": pr.get("url")}

    async def _container(self, contract: FixContract) -> str | None:
        """The container whose memory limit is meant where the fix doesn't say."""
        if not any(a.kind is ActionKind.PATCH_MEMORY_LIMIT and not a.params.get("container") for a in contract.actions):
            return None
        return next(iter((await self.executor.snapshot(self._workload(contract)[2])).get("memory_limits") or {}), None)

    async def _hold_until_merged(self, contract: FixContract, app: str) -> str:
        """The change stays and is not in Git yet: have it left alone for longer than a test takes. Says until when."""
        ns, dep, _ = self._workload(contract)
        try:
            if self.argo is not None:
                until = await asyncio.to_thread(self.argo.by_its_clock, time.time() + UNTIL_MERGED)
                rules = leave_alone(contract, await self._container(contract), until)
                also = await asyncio.to_thread(self.argo.hold, app, contract.id, ns, dep, rules, until)
                self._save(contract.id, held_until=_utc(until), argo_also=also)
        except Exception as exc:  # noqa: BLE001 - then the shorter time of the test goes on
            logger.warning("could not prolong the rule on %s: %s", app, exc)
        return _day(self._state(contract.id).get("held_until") or "")

    @staticmethod
    def _seen(live: dict) -> dict:
        """Of a snapshot, what ``changes_for`` needs."""
        return {k: live[k] for k in ("replicas", "memory_limits", "memory_mb") if k in live}

    def _kept(self, contract_id: str) -> bool:
        att = self.memory.get_attempt(contract_id)
        return bool(att and (att.detail or {}).get("kept"))

    def _write_in_tree(self, contract: FixContract, source: WorkloadSource, dep: str,
                       changes: list[Change]) -> list[dict]:
        """Edit the workload's file in this fix's own tree; [] (and no tree left) when Git already agrees."""
        tree = self.repo.tree(contract.id, self.config.base_branch)
        path = tree / source.file
        try:
            new_text, diffs = patch_document(path.read_text(encoding="utf-8"), source, dep, changes)
        except Exception:
            self.repo.drop(contract.id)
            raise
        if not diffs:
            self.repo.drop(contract.id)
            return []
        path.write_text(new_text, encoding="utf-8")
        return diffs

    def _verdict_trailers(self, contract: FixContract, evidence: Evidence) -> dict[str, str]:
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        # checked before and after on the workload itself is an improvement, never a proof
        weak = moved_by_itself(contract.model_dump(mode="json"))
        trailers = {"Sniffdog-Verdict": "improved" if evidence is Evidence.CANARY else "weak proof" if weak else "proven"}
        if receipt:
            trailers["Sniffdog-Receipt"] = str((receipt.get("integrity") or {}).get("chain_sha256", ""))
        return trailers

    def _open_pr(self, contract: FixContract, source: WorkloadSource, dep: str, changes: list[Change],
                 evidence: Evidence, until: str = "") -> dict:
        diffs = self._write_in_tree(contract, source, dep, changes)
        if not diffs:
            return {"state": "no_change", "file": source.file, "note": "Git already has the verified values"}
        what = quiet(", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in diffs))
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        title = f"fix({kinds.plain(dep)}): {what} [sniffdog {contract.id}, {evidence.value}]"
        commit = self.repo.commit_in(contract.id, [source.file], f"{title}\n\n{quiet(contract.hypothesis)}",
                                     self.config.author, {
                                         "Sniffdog-Contract": contract.id, **self._verdict_trailers(contract, evidence),
                                         **({"Argo-CD": f"leaves this change alone until {until}, merge it before then"} if until else {})})
        self.repo.push(contract.id)
        branch = self.repo.branch(contract.id)
        pr = self.prs.open(self.config.repo, branch, self.config.base_branch, title,
                           self._body(contract, diffs, evidence, receipt, until, self._state(contract.id).get("argo_also") or ""))
        return {**pr, "file": source.file, "diffs": diffs, "commit": commit, "branch": branch}

    # ── another agent's fix: committed at submission, pushed only when a person promotes it ──────

    def manages(self, contract: FixContract) -> bool:
        ns, dep, _ = self._workload(contract)
        return bool(dep) and self.config.source_for(ns, dep) is not None

    async def prepare_fix(self, contract: FixContract) -> dict | None:
        """Write the agent's change into its own tree and commit it, so the approval card shows the exact diff."""
        ns, dep, _ = self._workload(contract)
        source = self.config.source_for(ns, dep) if dep else None
        if source is None:
            return None
        if why := await self._autoscaled(contract):
            self._save(contract.id, state="not_written", note=why)
            return {"state": "not_written", "note": why}
        try:  # how many containers there are; the change itself is the agent's
            live = await self.executor.snapshot(self._workload(contract)[2])
        except Exception:  # noqa: BLE001 - no cluster here
            live = {}
        changes = changes_for(contract, live)
        try:
            diffs = await asyncio.to_thread(self._write_in_tree, contract, source, dep, changes)
        except (ValueError, TreeLimit) as exc:
            self._save(contract.id, state="not_written", note=str(exc))
            return {"state": "not_written", "note": str(exc)}
        if not diffs:
            self._save(contract.id, state="no_change", note="Git already has this change")
            return {"state": "no_change", "note": "Git already has this change"}
        what = quiet(", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in diffs))
        commit = await asyncio.to_thread(
            self.repo.commit_in, contract.id, [source.file],
            f"fix({kinds.plain(dep)}): {what} [{contract.source_ref}, sniffdog {contract.id}]\n\n{quiet(contract.hypothesis)}",
            self.config.author, {"Sniffdog-Contract": contract.id, "Sniffdog-Agent": contract.source_ref})
        branch = self.repo.branch(contract.id)
        self._save(contract.id, state="committed", branch=branch, file=source.file, diffs=diffs, commit=commit)
        return {"state": "committed", "branch": branch, "file": source.file, "diffs": diffs,
                "diff": await asyncio.to_thread(self.repo.diff, contract.id)}

    def diff_for(self, contract_id: str) -> str:
        return self.repo.diff(contract_id)

    async def promote(self, contract: FixContract) -> dict:
        """Push the proven fix's branch and open its pull request (production changes when it is merged)."""
        state = self._state(contract.id)
        if not state.get("branch"):
            raise ValueError(state.get("note") or "this fix has no git tree to promote")
        await asyncio.to_thread(self.repo.push, contract.id)
        receipt = self.receipt_fn(contract.id) if self.receipt_fn else None
        what = quiet(", ".join(f"{d['field']} {d['old']} -> {d['new']}" for d in state.get("diffs", [])))
        _, dep, _ = self._workload(contract)
        title = f"fix({kinds.plain(dep)}): {what} [{contract.source_ref}, proven by sniffdog {contract.id}]"
        pr = await asyncio.to_thread(self.prs.open, self.config.repo, state["branch"], self.config.base_branch,
                                     title, self._body(contract, state.get("diffs", []), Evidence.CAUSAL, receipt))
        return self._save(contract.id, **{**pr, "branch": state["branch"]})

    @staticmethod
    def _body(contract: FixContract, diffs: list[dict], evidence: Evidence, receipt: dict | None, until: str = "", also: str = "") -> str:
        from .receipts import render_markdown

        lines = ["This change was **verified in the cluster before this PR was opened** "
                 f"(evidence: `{evidence.value}`). Merging makes Git match what is running.", "",
                 "| field | in Git | verified live |", "|---|---|---|"]
        lines += ["| " + " | ".join(code(d[k], cell=True) for k in ("path", "old", "new")) + " |" for d in diffs]
        if receipt:
            integ = receipt.get("integrity") or {}
            lines += ["", f"Receipt #{integ.get('seq')} · chain `{integ.get('chain_sha256')}` · verify with "
                      f"`sniffdog verify`", "", "<details><summary>Fix receipt</summary>", "",
                      render_markdown(receipt), "</details>"]
        if until:  # for whoever merges or closes this, and may never have heard of Sniffdog
            lines += ["", f"**Argo CD** leaves the fields above alone until **{until}**, so that the tested change stays live. Merge this before "
                      "then: afterwards Argo CD applies what Git says. Everything else in the application keeps syncing."
                      + (f" {words(also)}." if also else ""), "",
                      "Until then it doesn't apply another value for these fields either. `sniffdog gitops sync` ends that earlier: after "
                      "the merge, or when this is closed without merging (then Argo CD puts the old values back at once"
                      + (f"; {new}, which Git never had, stays until somebody removes it" if (new := _never_in_git(diffs)) else "") + ")."]
        return "\n".join(lines)

    async def _release(self, cid: str, state: dict) -> bool:
        """Argo CD keeps the workload as it is in Git again. False when it was not asked for anything else."""
        if self.argo is None or not state.get("argo_app") or not (state.get("held_until") or state.get("self_heal_paused")):
            return False
        await asyncio.to_thread(self.argo.release, state["argo_app"], cid)
        self._save(cid, held_until="", **({"self_heal_paused": False} if state.get("self_heal_paused") else {}))
        return True

    def _where(self, contract: FixContract, state: dict, fetch: bool = True) -> str:
        """open, merged or closed. The hosting service says so where there is a token for it. Git itself knows as well, wherever it is
        hosted: the change is in the base branch, or its own branch is ``gone``."""
        if state["state"] == "open":
            try:
                return self.prs.state(state)
            except Exception as exc:  # noqa: BLE001 - no token any more, or no way there
                logger.info("could not ask about the pull request of %s: %s", contract.id, exc)
        ns, dep, _ = self._workload(contract)
        source = self.config.source_for(ns, dep) if dep else None
        changes = changes_for(contract, state.get("live") or {})
        if fetch:
            self.repo.look(self.config.base_branch)
        text = self.repo.text_at(f"origin/{self.config.base_branch}", source.file) if source and changes else None
        try:
            if text is not None and not patch_document(text, source, dep, changes)[1]:
                return "merged"
        except ValueError:  # the file was moved or rewritten since
            pass
        return "gone" if state["state"] in ("open", "branch_pushed") and not self.repo.still_pushed(contract.id) else "open"

    async def _taken_up(self, contract: FixContract, app: str, wait: float) -> bool:
        """Whether Argo CD is at a commit in which the workload's file is as it is in the base branch now. Before that, ending the rule
        would let it put the tested change back."""
        ns, dep, _ = self._workload(contract)
        file, base = self.config.source_for(ns, dep).file, f"origin/{self.config.base_branch}"

        def there() -> bool:
            self.repo.look(self.config.base_branch)
            now = self.repo.text_at(base, file)
            return now is not None and any(self.repo.text_at(rev, file) == now for rev in self.argo.revisions(app))

        if await asyncio.to_thread(there):
            return True
        await asyncio.to_thread(self.argo.look_again, app)
        until = time.time() + wait
        while not await asyncio.to_thread(there):
            if time.time() >= until:
                return False
            await asyncio.sleep(2)
        return True

    async def sync(self) -> list[dict]:
        """Follow what was opened or only pushed, and end the rules in Argo CD that are not needed any more."""
        out, fetch = [], True
        for att in self.memory.list_attempts(statuses=["finished"], limit=500):
            contract, st, now, ended = att.contract, (att.detail or {}).get("gitops") or {}, None, False
            app = st.get("argo_app") if st.get("held_until") or st.get("self_heal_paused") else None
            live = att.outcome is Outcome.CONFIRMED and contract.source != "agent" or st.get("state") == "kept"
            try:
                if st.get("state") in ("open", "branch_pushed", *(("kept", "not_written") if app else ())):
                    now = await asyncio.to_thread(self._where, contract, st, fetch)
                    now, fetch = None if now == "open" else now, False
                in_git = now == "merged" or st.get("state") in ("merged", "no_change")
                if app and (now in ("closed", "gone") or not live or in_git and await self._taken_up(contract, app, PATIENCE if now else 0.0)):
                    ended = await self._release(contract.id, st)
            except Exception as exc:  # noqa: BLE001 - the others are still looked at
                out.append({"contract_id": contract.id, "state": "unknown", "note": " ".join(str(exc).split())[:300]})
                continue
            if now is None and not ended:
                continue
            if now in ("closed", "gone"):
                note = "closed without merging" if now == "closed" else "its branch is gone, and Git does not have the tested values"
                new = _never_in_git(st.get("diffs") or [])
                note += (f": Argo CD keeps {app} as it is in Git again, and will revert the live change" + (
                    f". {new} was never in Git, so it stays until somebody removes it" if new else "")) if ended else ": the change is live but not in Git"
                now = "closed"
            elif not app:
                note = None
            elif ended:
                note = (f"Argo CD is at that commit, and keeps {app} as it is in Git again" if live else
                        f"Argo CD keeps {app} as it is in Git again")
            else:
                note = f"Argo CD has not taken it up yet, so it still leaves the change alone, until {_day(st.get('held_until') or '')} at most"
            if now:
                self._save(contract.id, state=now, note=note)
                await asyncio.to_thread(self.repo.drop, contract.id)  # its tree has done its job
            out.append({"contract_id": contract.id, "state": now or "argo", "note": note})
        return out


def tidy(argo: ArgoCD) -> list[dict]:
    """Take away the rules whose time is up, whoever they are from: they do nothing any more."""
    out, held = [], argo.held()
    now = _utc(argo.by_its_clock(time.time())) if held else ""
    for app, fixes in held:
        for fix, h in fixes.items():
            if str(h.get("until") or "9") < now:
                argo.release(app, fix)
                out.append({"contract_id": fix, "state": "argo", "note": f"Argo CD keeps {app} as it is in Git again: the time for the "
                                                                         f"change to {h.get('what')} was up"})
    return out


def argo_from_env() -> ArgoCD:
    from kubernetes import client

    from . import kube

    api = kube.api_client(os.getenv("SNIFFDOG_KUBE_CONTEXT") or None)
    return ArgoCD(client.CustomObjectsApi(api), client.AppsV1Api(api), os.getenv("SNIFFDOG_ARGOCD_NAMESPACE", "argocd"))


def hook_from_env(memory, executor, receipt_fn=None) -> GitOpsHook | None:
    config = GitOpsConfig.from_env()
    if config is None:
        return None
    token = os.getenv("SNIFFDOG_GITHUB_TOKEN") or os.getenv("GITHUB_TOKEN")
    prs = GitHubPRs(token) if token and "github.com" in config.repo else PullRequests()
    argo = None
    if os.getenv("SNIFFDOG_ARGOCD", "auto").lower() != "off":
        try:
            argo = argo_from_env()
        except Exception as exc:
            logger.info("Argo CD integration off: %s", exc)
    hook = GitOpsHook(config, memory, executor, prs=prs, argo=argo, receipt_fn=receipt_fn)
    try:
        hook.repo.prune()  # trees whose folders were removed while Sniffdog was down
    except Exception as exc:
        logger.info("could not prune git trees: %s", exc)
    return hook
