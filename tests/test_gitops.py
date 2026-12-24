"""GitOps: verified fixes become PRs, files keep their comments, and Argo self-heal is paused only as needed."""

import asyncio
import copy
import json
import re
import subprocess
import time

import httpx
import pytest

from backend.harness import Outcome
from backend.harness.collab import Workspace
from backend.harness.gitops import (
    ArgoCD,
    Change,
    GitHubPRs,
    GitOpsConfig,
    GitOpsHook,
    PullRequests,
    WorkloadSource,
    patch_document,
)

from .harness_helpers import contract
from .test_causal_canary import add, rig

VALUES = """\
# checkout service, production
replicaCount: 4   # keep >= 3 for the SLO
image:
  tag: "1.4.2"
resources:
  limits:
    memory: 512Mi  # raised in INC-1201
"""

MANIFEST = """\
---
apiVersion: v1
kind: Service
metadata:
  name: checkout-api
---
# the workload
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout-api
spec:
  replicas: 2
  template:
    spec:
      containers:
        - name: app
          image: shop/checkout:1.4
          resources:
            limits:
              memory: 512Mi
"""


def run(coro):
    return asyncio.run(coro)


# ── file edits ──────────────────────────────────────────────────────────────

def test_helm_values_are_edited_in_place_keeping_comments_and_quotes():
    text, diffs = patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values"), "checkout-api",
                                 [Change("memory_limit", "640Mi", "app"), Change("replicas", 4)])
    assert diffs == [{"field": "memory_limit", "path": "resources.limits.memory", "old": "512Mi", "new": "640Mi"}]
    assert "memory: 640Mi  # raised in INC-1201" in text
    assert "# checkout service, production" in text and 'tag: "1.4.2"' in text
    assert "replicaCount: 4   # keep >= 3 for the SLO" in text  # unchanged field untouched


def test_unchanged_values_produce_no_edit():
    text, diffs = patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values"), "x",
                                 [Change("memory_limit", "512Mi", "app")])
    assert diffs == [] and text == VALUES


def test_manifests_edit_only_the_named_deployment_in_a_multi_document_file():
    text, diffs = patch_document(MANIFEST, WorkloadSource(file="k.yaml"), "checkout-api",
                                 [Change("replicas", 3), Change("memory_limit", "768Mi", "app")])
    assert {d["field"] for d in diffs} == {"replicas", "memory_limit"}
    assert "kind: Service" in text and "# the workload" in text
    assert "replicas: 3" in text and "memory: 768Mi" in text
    with pytest.raises(ValueError):
        patch_document(MANIFEST, WorkloadSource(file="k.yaml"), "nope", [Change("replicas", 3)])


def test_workload_mapping_most_specific_wins():
    cfg = GitOpsConfig(repo="r", workloads={
        "shop/checkout-api": WorkloadSource(file="apps/checkout/values.yaml", format="helm-values"),
        "shop/*": WorkloadSource(file="k8s/shop/{deployment}.yaml"),
        "pay/api-*": WorkloadSource(file="pay/{deployment}.yaml"),
    })
    assert cfg.source_for("shop", "checkout-api").file == "apps/checkout/values.yaml"
    assert cfg.source_for("shop", "cart").file == "k8s/shop/cart.yaml"
    assert cfg.source_for("pay", "api-gw").file == "pay/api-gw.yaml"
    assert cfg.source_for("other", "x") is None


# ── hosting and Argo CD ─────────────────────────────────────────────────────

def test_github_pull_request_shape():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path.endswith("/pulls") and req.method == "POST":
            return httpx.Response(201, json={"html_url": "https://github.com/acme/deploy/pull/7", "number": 7,
                                             "head": {"ref": "sniffdog/fc_1"}})
        if req.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"merged": True, "state": "closed"})
        return httpx.Response(200, json={})

    gh = GitHubPRs("t", transport=httpx.MockTransport(handler))
    pr = gh.open("https://github.com/acme/deploy.git", "sniffdog/fc_1", "main", "fix(x): y", "body")
    assert pr["url"].endswith("/pull/7") and pr["repo"] == "acme/deploy"
    assert seen[0][2] == {"title": "fix(x): y", "head": "sniffdog/fc_1", "base": "main", "body": "body"}
    assert seen[1][1].endswith("/issues/7/labels")
    assert gh.state(pr) == "merged"
    assert GitHubPRs.slug("git@github.com:acme/deploy.git") == "acme/deploy"


class FakeArgo:
    """Argo CD as its controller behaves towards one Application (the real one is asked in tests/control_plane/check_argocd.py). It
    keeps the workload as it is in Git at the commit it knows: by itself after a new commit, whatever that changed, and at once with
    self-heal. What a rule takes out of both versions is no difference, and a sync leaves it as it is live."""

    def __init__(self, self_heal=True, remote=None, ex=None):
        self.app = {"metadata": {"name": "checkout-prod", "annotations": {}, "labels": {}, "resourceVersion": "1"},
                    "spec": {"syncPolicy": {"automated": {"selfHeal": self_heal}}}, "status": {"sync": {}}}
        self.others, self.patches, self.put_back = {}, [], []  # (plural, name) -> object; what it was sent; (live, Git) it undid
        self.remote, self.ex, self.asleep, self.later = remote, ex, False, 0.0
        self.known = self.synced = self.head()

    def head(self):
        return subprocess.run(["git", "rev-parse", "main"], cwd=self.remote, capture_output=True, text=True).stdout.strip() if self.remote else ""

    def in_git(self, revision):
        text = subprocess.run(["git", "show", f"{revision}:apps/checkout/values-prod.yaml"], cwd=self.remote, capture_output=True, text=True).stdout
        return int(re.search(r"memory: (\d+)Mi", text).group(1))

    def leaves_memory_alone(self):
        for rule in self.app["spec"].get("ignoreDifferences") or []:
            for expr in rule["jqPathExpressions"]:
                about = expr.startswith(".spec | ") or '.resources.limits["memory"]' in expr
                if about and rule["name"] == "checkout-api" and time.time() + self.later < int(re.search(r"now < (\d+)", expr).group(1)):
                    return "RespectIgnoreDifferences=true" in self.app["spec"]["syncPolicy"].get("syncOptions", [])
        return False

    def turn(self, look=False):
        """One round of its controller."""
        if self.ex is None:
            return
        if look and not self.asleep:
            self.known = self.head()
        dep = self.ex.state.setdefault(("default", "checkout-api"), {"replicas": 2, "memory_mb": 512})
        want, live, auto = self.in_git(self.known), dep["memory_mb"], self.app["spec"]["syncPolicy"].get("automated")
        if want != live and not self.leaves_memory_alone() and auto and (auto.get("selfHeal") or self.known != self.synced):
            self.put_back.append((live, want))
            dep["memory_mb"] = want
        self.synced = self.known
        self.app["status"]["sync"]["revision"] = self.known

    def get_namespaced_custom_object(self, g, v, ns, plural, name):
        if (plural, name) == ("applications", self.app["metadata"]["name"]):
            self.turn()
            return copy.deepcopy(self.app)
        if (plural, name) in self.others:
            return self.others[plural, name]
        raise NotThere()

    def list_namespaced_custom_object(self, g, v, ns, plural, label_selector=""):
        key, _, value = label_selector.partition("=")
        return {"items": [copy.deepcopy(self.app)] if self.app["metadata"]["labels"].get(key) == value else []}

    def patch_namespaced_custom_object(self, g, v, ns, plural, name, body):
        self.patches.append(body)
        merge(self.app, copy.deepcopy(body))
        self.turn(look=self.app["metadata"]["annotations"].pop("argocd.argoproj.io/refresh", None) is not None)


class NotThere(Exception):
    status = 404


def merge(obj, patch):
    """A JSON merge patch, as the API server applies it."""
    for k, v in patch.items():
        if v is None:
            obj.pop(k, None)
        elif isinstance(v, dict):
            merge(obj.setdefault(k, {}), v)
        else:
            obj[k] = v


class FakeApps:
    def read_namespaced_deployment(self, name, ns):
        return {"metadata": {"labels": {"app.kubernetes.io/instance": "checkout-prod"}, "annotations": {}}}


# ── end to end on a real git remote ─────────────────────────────────────────

class RecordingPRs(PullRequests):
    name = "recording"

    def __init__(self):
        self.opened, self.final = [], "open"

    def open(self, repo_url, branch, base, title, body):
        self.opened.append({"branch": branch, "base": base, "title": title, "body": body})
        return {"url": f"https://git.example/pr/{len(self.opened)}", "number": len(self.opened), "state": "open",
                "branch": branch}

    def state(self, pr):
        return self.final


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def remote(tmp_path):
    bare = tmp_path / "deploy.git"
    git(tmp_path, "init", "--quiet", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "--quiet", str(bare), str(seed))
    (seed / "apps" / "checkout").mkdir(parents=True)
    (seed / "apps" / "checkout" / "values-prod.yaml").write_text(VALUES, encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    git(seed, "push", "--quiet", "origin", "main")
    return bare, tmp_path


def wire(scenario, remote, *, causal=True):
    bare, tmp = remote
    h, ex, mem, events = rig(scenario) if causal else rig(scenario, causal=None)
    ws = Workspace(mem)
    h.subscribe(ws.on_harness_event)
    cfg = GitOpsConfig(repo=str(bare), workloads={
        "default/checkout-api": WorkloadSource(file="apps/checkout/values-prod.yaml", format="helm-values")})
    prs, api = RecordingPRs(), FakeArgo(remote=bare, ex=ex)
    hook = GitOpsHook(cfg, mem, ex, prs=prs, argo=ArgoCD(api, FakeApps()), workdir=tmp / "work",
                      receipt_fn=ws.issue_receipt)
    h.hooks.append(hook)
    return h, ex, mem, ws, hook, prs, api


def test_a_proven_fix_becomes_a_pull_request_with_its_receipt(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_gitops1", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED, report.detail

    (pr,) = prs.opened
    assert pr["branch"] == "sniffdog/fix/fc_gitops1" and pr["base"] == "main"
    assert "memory_limit 512Mi -> 640Mi" in pr["title"] and "causal" in pr["title"]
    receipt = ws.receipt(ws.ensure_user("alice"), c.id)
    assert receipt["integrity"]["chain_sha256"] in pr["body"]  # the PR points at the sealed receipt
    assert "| `resources.limits.memory` | `512Mi` | `640Mi` |" in pr["body"]

    bare, tmp = remote
    pushed = subprocess.run(["git", "show", "sniffdog/fix/fc_gitops1:apps/checkout/values-prod.yaml"], cwd=bare,
                            capture_output=True, text=True, check=True).stdout
    assert "memory: 640Mi  # raised in INC-1201" in pushed and "# checkout service, production" in pushed

    st = mem.get_attempt(c.id).detail["gitops"]
    assert st["state"] == "open" and st["argo_app"] == "checkout-prod" and st["held_until"]
    assert live(ex) == 640 and api.put_back == [] and api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True  # never switched off

    merged(remote, "sniffdog/fix/fc_gitops1")
    prs.final = "merged"
    (done,) = run(hook.sync())
    assert (done["state"], done["note"]) == ("merged", "Argo CD is at that commit, and keeps checkout-prod as it is in Git again")
    assert "ignoreDifferences" not in api.app["spec"] and api.app["metadata"]["annotations"] == api.app["metadata"]["labels"] == {}
    assert live(ex) == 640 and api.put_back == []
    assert mem.get_attempt(c.id).detail["gitops"]["state"] == "merged" and run(hook.sync()) == []


def live(ex):
    return ex.state["default", "checkout-api"]["memory_mb"]


def merged(remote, branch):
    """The hosting service merges it, as one squashed commit of its own."""
    seed = remote[1] / "seed"
    git(seed, "pull", "--quiet", "origin", "main")
    git(seed, "fetch", "--quiet", "origin", branch)
    git(seed, "checkout", "--quiet", "FETCH_HEAD", "--", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "merged")
    git(seed, "push", "--quiet", "origin", "main")


def test_a_closed_pr_ends_the_rule_and_warns(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_gitops2", within=300, sustain=20))
    run(h.execute(c.id, approved_by="alice"))
    prs.final = "closed"
    (res,) = run(hook.sync())
    assert res["state"] == "closed" and "revert" in res["note"]
    api.turn()
    assert live(ex) == 512 and "ignoreDifferences" not in api.app["spec"]


def test_a_failed_fix_opens_nothing_and_leaves_no_rule(remote):
    # before/after verification of a fix that does nothing: refuted and rolled back
    h, ex, mem, ws, hook, prs, api = wire("harmful", remote, causal=False)
    c = add(mem, contract(cid="fc_gitops3", within=60, sustain=10, abort=False))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.REFUTED, report.detail
    assert prs.opened == [] and api.put_back == []
    assert api.patches[0]["spec"]["ignoreDifferences"] and "ignoreDifferences" not in api.app["spec"]  # there was one while it was tested
    assert api.app["spec"]["syncPolicy"].get("syncOptions") is None


def test_if_argo_cannot_be_asked_the_change_is_not_applied(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)

    def broken(*a, **k):
        raise RuntimeError("forbidden: applications.argoproj.io")

    api.patch_namespaced_custom_object = broken
    c = add(mem, contract(cid="fc_gitops4", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.BLOCKED and "self-heal" in report.detail
    assert ex.applied == []  # the canary arms ran, but the real workload was never touched
