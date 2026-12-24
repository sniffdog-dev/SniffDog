"""A tested change stays live until Git has it, and Argo CD keeps the workload as it is in Git again in every ending: whatever the
repository is hosted on, whoever comes back, and also when nobody does."""

import copy
import time

import pytest

from backend.harness import FixHarness, Outcome, gitops
from backend.harness.contract import Action, ActionKind, ContainerPatch
from backend.harness.gitops import (
    HOLDS,
    PAUSE_ANNOTATION,
    ArgoCD,
    ArgoSelfHeal,
    Change,
    PullRequests,
    WorkloadSource,
    leave_alone,
    patch_document,
)

from .harness_helpers import contract
from .test_causal_canary import add
from .test_gitops import MANIFEST, VALUES, FakeApps, FakeArgo, git, live, merged, remote, run, wire  # noqa: F401 - remote is a fixture


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(gitops, "PATIENCE", 0.0)


def proven(remote, cid="fc_a", plain=True):
    """A fix proven and shipped, its branch pushed: (hook, api, executor, memory, contract)."""
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    if plain:  # no token, GitLab, Bitbucket, anything else
        hook.prs = PullRequests()
    c = add(mem, contract(cid=cid, within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.CONFIRMED and live(ex) == 640, report.detail
    return h, hook, api, ex, mem, c


def state(mem, c):
    return mem.get_attempt(c.id).detail["gitops"]


def rules(api):
    return [r["name"] for r in api.app["spec"].get("ignoreDifferences") or []]


def commit(remote, text=None, message="something else", file="apps/other/note.txt"):
    seed = remote[1] / "seed"
    git(seed, "pull", "--quiet", "origin", "main")
    (seed / file).parent.mkdir(parents=True, exist_ok=True)
    (seed / file).write_text(text or f"{message} {time.time_ns()}", encoding="utf-8")
    git(seed, "add", ".")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", message)
    git(seed, "push", "--quiet", "origin", "main")


# ── while it is not in Git ──────────────────────────────────────────

def test_the_next_commit_of_anybody_does_not_put_the_change_back(remote):
    _, hook, api, ex, mem, c = proven(remote)
    assert state(mem, c)["state"] == "branch_pushed"
    for _ in range(2):
        commit(remote)
        api.turn(look=True)
    assert live(ex) == 640 and api.put_back == [] and api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True
    assert run(hook.sync()) == [] and rules(api) == ["checkout-api"]


def test_the_branch_and_the_answer_say_until_when(remote):
    _, hook, api, ex, mem, c = proven(remote)
    text = git_out(remote[0], "log", "-1", "--format=%B", "sniffdog/fix/fc_a")
    until = ArgoCD.holds(api.app)
    day = gitops._day(until[c.id]["until"])
    assert f"Argo-CD: leaves this change alone until {day}, merge it before then" in text
    assert 6.9 * 86400 < gitops_seconds(until[c.id]["until"]) - time.time() < 7.1 * 86400


def git_out(cwd, *args):
    import subprocess

    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=True).stdout


def gitops_seconds(stamp):
    from datetime import datetime, timezone

    return datetime.strptime(stamp, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()


# ── every ending ────────────────────────────────────────────────────

def test_merged_without_a_token_for_the_host(remote):
    _, hook, api, ex, mem, c = proven(remote)
    merged(remote, "sniffdog/fix/fc_a")  # squashed: our own commit is in no history
    (done,) = run(hook.sync())
    assert done == {"contract_id": c.id, "state": "merged", "note": "Argo CD is at that commit, and keeps checkout-prod as it is in Git again"}
    assert rules(api) == [] and live(ex) == 640 and api.put_back == [] and api.app["spec"]["syncPolicy"] == {"automated": {"selfHeal": True}}
    assert run(hook.sync()) == []


def test_merged_but_argo_has_not_looked_yet(remote):
    _, hook, api, ex, mem, c = proven(remote)
    merged(remote, "sniffdog/fix/fc_a")
    api.asleep = True
    (done,) = run(hook.sync())
    assert done["state"] == "merged" and "has not taken it up yet" in done["note"] and rules(api) == ["checkout-api"]
    assert run(hook.sync()) == [] and live(ex) == 640  # told once
    api.asleep = False
    (done,) = run(hook.sync())
    assert done["state"] == "argo" and rules(api) == [] and api.put_back == [] and live(ex) == 640


def test_its_branch_was_deleted_without_a_merge(remote):
    _, hook, api, ex, mem, c = proven(remote)
    git(remote[0], "branch", "-D", "sniffdog/fix/fc_a")
    (done,) = run(hook.sync())
    assert done["state"] == "closed" and done["note"] == ("its branch is gone, and Git does not have the tested values: Argo CD keeps "
                                                          "checkout-prod as it is in Git again, and will revert the live change")
    api.turn()
    assert rules(api) == [] and live(ex) == 512


def test_the_token_is_no_longer_good(remote):
    _, hook, api, ex, mem, c = proven(remote, plain=False)

    def refused(pr):
        raise RuntimeError("401 Unauthorized")

    hook.prs.state = refused
    assert run(hook.sync()) == []
    merged(remote, "sniffdog/fix/fc_a")
    assert run(hook.sync())[0]["state"] == "merged" and rules(api) == []


def test_merged_with_another_number_than_the_tested_one(remote):
    _, hook, api, ex, mem, c = proven(remote, plain=False)
    commit(remote, VALUES.replace("memory: 512Mi", "memory: 768Mi"), "more, to be safe", "apps/checkout/values-prod.yaml")
    hook.prs.final = "merged"
    assert run(hook.sync())[0]["state"] == "merged" and rules(api) == []
    api.turn()
    assert live(ex) == 768  # what people wrote into Git counts


def test_our_process_dies_in_the_middle(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_dead", within=300, sustain=20))
    assert mem.claim(c.id, "alice") and run(hook.before_apply(c)) is None and rules(api) == ["checkout-api"]
    ex.state["default", "checkout-api"] = {"replicas": 2, "memory_mb": 640}
    again = FixHarness(mem, [], h.metrics, ex)  # the next start
    again.hooks.append(hook)
    assert run(again.recover_inflight()) == ["fc_dead"]
    api.turn()
    assert rules(api) == [] and live(ex) == 512


def test_a_second_run_that_loses_the_claim_changes_nothing(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote, causal=False)
    c = add(mem, contract(cid="fc_two", within=300, sustain=20))
    mem.claim = lambda *a, **k: False  # another process was faster by a moment
    second = run(h.execute(c.id, approved_by="bob"))
    assert "another run already claimed this contract" in second.detail, second.detail
    assert api.patches == [] and ex.applied == [] and "gitops" not in mem.get_attempt(c.id).detail


def test_nobody_ever_comes_back(remote):
    _, hook, api, ex, mem, c = proven(remote)
    api.later = 8 * 86400
    api.turn()
    assert live(ex) == 512 and api.put_back == [(640, 512)]  # the rule still stands there, and does nothing any more
    api.app["metadata"]["annotations"][HOLDS] = api.app["metadata"]["annotations"][HOLDS].replace("2026-", "2020-").replace("2027-", "2020-")
    (done,) = gitops.tidy(hook.argo)  # somebody else's `sniffdog gitops sync`, on another machine
    assert "the time for the change to default/checkout-api was up" in done["note"] and rules(api) == []


def test_a_test_that_nobody_ends_holds_for_hours_not_days(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_t", within=300, sustain=20))
    assert run(hook.before_apply(c)) is None
    ex.state["default", "checkout-api"] = {"replicas": 2, "memory_mb": 640}
    api.later = 5 * 3600
    api.turn()
    assert live(ex) == 640
    api.later = 7 * 3600
    api.turn()
    assert live(ex) == 512


def test_a_change_that_goes_on_rolling_out_is_not_put_back_either(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    c = add(mem, contract(cid="fc_k", within=300, sustain=20))
    mem.claim(c.id, "alice")
    run(hook.before_apply(c))
    ex.state["default", "checkout-api"] = {"replicas": 2, "memory_mb": 640}
    from backend.harness import Evidence

    h._record(c, Outcome.INCONCLUSIVE, Evidence.CANARY, "still rolling out", kept=True)
    said = run(hook.after_verdict(c, Outcome.INCONCLUSIVE, Evidence.CANARY, "still rolling out"))
    assert "is not in Git. Argo CD leaves it alone until" in said["content"]
    api.turn()
    assert live(ex) == 640 and rules(api) == ["checkout-api"] and run(hook.sync()) == []
    commit(remote, VALUES.replace("memory: 512Mi", "memory: 640Mi"), "by hand", "apps/checkout/values-prod.yaml")
    assert run(hook.sync())[0]["state"] == "merged" and rules(api) == [] and live(ex) == 640


def test_git_could_not_be_written(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.repo.push = lambda cid: (_ for _ in ()).throw(RuntimeError("git push failed: remote: read-only deploy key"))
    events = []
    h.subscribe(events.append)
    c = add(mem, contract(cid="fc_w", within=300, sustain=20))
    assert run(h.execute(c.id, approved_by="alice")).outcome is Outcome.CONFIRMED
    (said,) = [e["content"] for e in events if e["type"] == "gitops"]
    assert "not written to Git: git push failed: remote: read-only deploy key. Write the change into the repository yourself: Argo CD leaves it " \
           "alone until" in said
    assert rules(api) == ["checkout-api"] and run(hook.sync()) == []
    commit(remote, VALUES.replace("memory: 512Mi", "memory: 640Mi"), "by hand", "apps/checkout/values-prod.yaml")
    assert run(hook.sync())[0]["state"] == "merged" and rules(api) == [] and live(ex) == 640


def test_what_an_older_version_paused_is_given_back(remote):
    _, hook, api, ex, mem, c = proven(remote)
    api.app["spec"] = {"syncPolicy": {"automated": {"selfHeal": False}}}
    api.app["metadata"].update(annotations={PAUSE_ANNOTATION: c.id}, labels={})
    hook._save(c.id, held_until="", self_heal_paused=True)
    merged(remote, "sniffdog/fix/fc_a")
    assert run(hook.sync())[0]["state"] == "merged"
    assert api.app["spec"]["syncPolicy"]["automated"]["selfHeal"] is True and PAUSE_ANNOTATION not in api.app["metadata"]["annotations"]


def test_self_heal_off_and_on_for_who_still_asks_for_it():
    api = FakeArgo()
    argo, heals = ArgoSelfHeal(api, FakeApps()), lambda: api.app["spec"]["syncPolicy"]["automated"]["selfHeal"]
    assert argo.pause("checkout-prod", "fc_1") is True and heals() is False
    assert argo.resume("checkout-prod", "fc_other") is False and heals() is False  # someone else's pause: leave it
    assert argo.resume("checkout-prod", "fc_1") is True and heals() is True and PAUSE_ANNOTATION not in api.app["metadata"]["annotations"]
    assert ArgoSelfHeal(FakeArgo(self_heal=False), FakeApps()).pause("checkout-prod", "fc_2") is False


# ── on the Application itself ───────────────────────────────────────

def test_other_rules_and_options_stay_as_they_are():
    api, theirs = FakeArgo(), {"group": "apps", "kind": "Deployment", "jsonPointers": ["/spec/replicas"]}
    api.app["spec"].update(ignoreDifferences=[theirs], syncPolicy={"syncOptions": ["CreateNamespace=true"]})
    was, argo = copy.deepcopy(api.app["spec"]), ArgoCD(api, FakeApps())
    for fix, name in (("fc_1", "checkout-api"), ("fc_2", "cart")):  # two fixes on one application
        argo.hold("checkout-prod", fix, "shop", name, [".spec | select(now < 9)"], 9)
    assert [r.get("name") for r in api.app["spec"]["ignoreDifferences"]] == [None, "checkout-api", "cart"]
    assert api.app["spec"]["syncPolicy"]["syncOptions"] == ["CreateNamespace=true", "RespectIgnoreDifferences=true"]
    assert argo.release("checkout-prod", "fc_1") is True and [r.get("name") for r in api.app["spec"]["ignoreDifferences"]] == [None, "cart"]
    assert argo.release("checkout-prod", "fc_1") is False
    argo.release("checkout-prod", "fc_2")
    assert api.app["spec"] == was
    api.app["spec"]["syncPolicy"]["syncOptions"] = ["RespectIgnoreDifferences=true"]  # theirs from before: it stays
    argo.hold("checkout-prod", "fc_3", "shop", "cart", ["x"], 9)
    argo.release("checkout-prod", "fc_3")
    assert api.app["spec"]["syncPolicy"]["syncOptions"] == ["RespectIgnoreDifferences=true"]


def test_somebody_else_changes_the_application_at_the_same_time():
    api = FakeArgo()
    send, raced = api.patch_namespaced_custom_object, []

    class Conflict(Exception):
        status = 409

    def patch(*a):
        assert a[-1]["metadata"]["resourceVersion"] == "1"
        if not raced:
            raced.append(1)
            raise Conflict
        return send(*a)

    api.patch_namespaced_custom_object = patch
    ArgoCD(api, FakeApps()).hold("checkout-prod", "fc_1", "shop", "cart", ["x"], 9)
    assert rules(api) == ["cart"] and raced


IGNORES = [{"jsonPointers": ["/spec/ignoreDifferences", "/spec/syncPolicy"]}]


@pytest.mark.parametrize("owner, ok, words", [
    ({"spec": {}}, False, "comes from the ApplicationSet apps, which writes the application again as it wants it"),
    ({"spec": {"syncPolicy": {"applicationsSync": "create-only"}}}, True, ""), ({"spec": {"ignoreApplicationDifferences": IGNORES}}, True, "")])
def test_an_application_that_comes_from_a_set_of_them(owner, ok, words):
    api = FakeArgo()
    api.app["metadata"]["ownerReferences"] = [{"kind": "ApplicationSet", "name": "apps"}]
    api.others["applicationsets", "apps"] = owner
    refused_or_not(api, ok, words)


@pytest.mark.parametrize("policy, ok", [({"automated": {"selfHeal": True}}, False), ({"automated": {}}, True)])
def test_an_application_that_is_itself_in_git(policy, ok):
    api = FakeArgo()
    api.app["metadata"]["annotations"]["argocd.argoproj.io/tracking-id"] = "root:argoproj.io/Application:argocd/checkout-prod"
    api.others["applications", "root"] = {"spec": {"syncPolicy": policy}}
    refused_or_not(api, ok, "is itself kept as it is in Git, by the application root")


def refused_or_not(api, ok, words):
    argo = ArgoCD(api, FakeApps())
    if ok:
        argo.lasts("checkout-prod")
        argo.hold("checkout-prod", "fc_1", "shop", "cart", ["x"], 9)
        assert rules(api) == ["cart"]
    else:
        with pytest.raises(gitops.CannotHold, match=words):
            argo.hold("checkout-prod", "fc_1", "shop", "cart", ["x"], 9)
        with pytest.raises(gitops.CannotHold, match=words):
            argo.lasts("checkout-prod")
        assert api.patches == []


def test_an_argo_that_does_not_know_such_rules_is_not_trusted():
    api = FakeArgo()
    send = api.patch_namespaced_custom_object

    def drops_what_it_does_not_know(*a):
        send(*a)
        for r in api.app["spec"].get("ignoreDifferences") or []:
            r.pop("jqPathExpressions", None)

    api.patch_namespaced_custom_object = drops_what_it_does_not_know
    with pytest.raises(gitops.CannotHold, match="2.3 or newer"):
        ArgoCD(api, FakeApps()).hold("checkout-prod", "fc_1", "shop", "cart", ["x"], 9)


class Marked:
    """A cluster in which every Deployment carries these marks."""

    def __init__(self, labels=None, annotations=None):
        self.meta = {"labels": labels or {}, "annotations": annotations or {}}

    def read_namespaced_deployment(self, name, ns):
        return {"metadata": self.meta}


def test_a_helm_release_is_not_an_application(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.argo._apps = Marked(labels={"app.kubernetes.io/instance": "some-helm-release"})
    c = add(mem, contract(cid="fc_h"))
    assert run(hook.before_apply(c)) is None and api.patches == []


def test_an_application_outside_of_argos_own_namespace():
    api, seen = FakeArgo(), []
    get = api.get_namespaced_custom_object
    api.get_namespaced_custom_object = lambda g, v, ns, plural, name: seen.append((ns, name)) or get(g, v, ns, plural, name)
    argo = ArgoCD(api, Marked(annotations={"argocd.argoproj.io/tracking-id": "team-a_checkout-prod:apps/Deployment:shop/cart"}))
    app = argo.find_app("shop", "cart")
    argo.hold(app, "fc_1", "shop", "cart", ["x"], 9)
    assert set(seen) == {("team-a", "checkout-prod")}


def test_flux_has_no_such_rule_so_the_change_belongs_into_the_repository(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.argo._apps = Marked(labels={"kustomize.toolkit.fluxcd.io/name": "apps", "kustomize.toolkit.fluxcd.io/namespace": "flux-system"})
    c = add(mem, contract(cid="fc_f", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.BLOCKED and ex.applied == []
    assert "Flux writes default/checkout-api as it is in Git again at every interval (Kustomization flux-system/apps)" in report.detail
    assert run(hook.refuses(c)) in report.detail and api.patches == []  # and it can be asked beforehand


def test_an_autoscalers_number_of_pods_never_gets_into_git(remote):
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)

    async def scaled_by(action):
        return "the autoscaler checkout-api sets how many pods default/checkout-api runs"

    ex.scaled_by = scaled_by
    c = add(mem, contract(cid="fc_hpa").model_copy(update={"actions": [
        Action(kind=ActionKind.SCALE_DEPLOYMENT, namespace="default", target="checkout-api", params={"replicas": 7})]}))
    assert "the autoscaler checkout-api" in run(hook.refuses(c)) and "the autoscaler checkout-api" in run(hook.before_apply(c))
    assert run(hook.prepare_fix(c))["state"] == "not_written" and api.patches == [] and not hook.repo.tree_path(c.id).exists()


# ── what the rule says ──────────────────────────────────────────────

def change(**action):
    return contract(cid="fc_x").model_copy(update={"actions": [Action(namespace="shop", target="web", **action)]})


def test_the_rule_names_the_changed_fields_and_its_end():
    box = '.spec.template.spec.containers[]? | select(.name == "app")'
    memory = [f'{box} | .resources.limits["memory"] | select(now < 99)', f"{box} | .resources.limits | select(now < 99 and . != null and length == 0)"]
    assert leave_alone(change(kind=ActionKind.PATCH_MEMORY_LIMIT, params={"increase_pct": 25, "container": "app"}), "side", 99.5) == memory
    assert leave_alone(change(kind=ActionKind.PATCH_MEMORY_LIMIT, params={"increase_pct": 25}), "app", 99.5) == memory
    assert leave_alone(change(kind=ActionKind.SCALE_DEPLOYMENT, params={"replicas": 4}), None, 99) == [".spec.replicas | select(now < 99)"]
    patch = ContainerPatch(container="app", image="web:2", env={"POOL": "40", "GONE": None})
    assert leave_alone(change(kind=ActionKind.PATCH_CONTAINER, container_patch=patch), None, 99) == [
        f"{box} | .image | select(now < 99)", f'{box} | .env[]? | select(.name == "POOL" and now < 99)',
        f'{box} | .env[]? | select(.name == "GONE" and now < 99)', f"{box} | .env | select(now < 99 and . != null and length == 0)"]


# ── whose value it is ───────────────────────────────────────────────

TWO = MANIFEST.replace("        - name: app\n", "        - name: proxy\n          resources:\n            limits:\n              memory: 64Mi\n        - name: app\n")


def test_a_memory_limit_goes_to_the_container_it_was_tested_on():
    text, diffs = patch_document(TWO, WorkloadSource(file="k.yaml", container="proxy"), "checkout-api", [Change("memory_limit", "640Mi", "app")])
    assert [d["path"] for d in diffs] == ["containers[app].resources.limits.memory"] and "memory: 64Mi" in text
    with pytest.raises(ValueError, match="no container 'sidecar'"):  # it went to the first one
        patch_document(TWO, WorkloadSource(file="k.yaml"), "checkout-api", [Change("memory_limit", "640Mi", "sidecar")])


@pytest.mark.parametrize("ch", [Change("memory_limit", "640Mi", "app", alone=False),
                                Change("container", ContainerPatch(container="app", image="web:2"), "app", alone=False)])
def test_a_values_file_is_one_containers(ch):
    paths = {"image": "image.tag"}
    with pytest.raises(ValueError, match="has several containers and this was tested on app; say whose values v.yaml holds"):
        patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values", paths=paths), "x", [ch])
    with pytest.raises(ValueError, match="tested on the container app, and v.yaml holds the values of proxy"):
        patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values", container="proxy", paths=paths), "x", [ch])
    assert patch_document(VALUES, WorkloadSource(file="v.yaml", format="helm-values", container="app", paths=paths), "x", [ch])[1]


def test_what_git_never_had_is_not_promised_to_be_put_back():
    old, new = {"path": "containers[app].env.MODE", "old": "a", "new": "b"}, {"path": "containers[app].env.POOL", "old": None, "new": "40"}
    c = contract(cid="fc_b")
    from backend.harness import Evidence

    said = gitops.GitOpsHook._body(c, [old, new], Evidence.CAUSAL, None, "31 December, 10:00 UTC")
    assert "puts the old values back at once; POOL, which Git never had, stays until somebody removes it)" in said
    assert "puts the old values back at once)." in gitops.GitOpsHook._body(c, [old], Evidence.CAUSAL, None, "31 December, 10:00 UTC")


# ── what a person sees ──────────────────────────────────────────────

def test_the_first_screen_says_what_argo_still_leaves_alone(monkeypatch):
    from io import StringIO

    from kubernetes import client
    from rich.console import Console

    from sniffdog import hello, leaving

    api = FakeArgo()
    monkeypatch.setattr(client, "CustomObjectsApi", lambda a: api)
    assert gitops.still_held(object()) == [] and gitops.still_held(None) == []
    ArgoCD(api, FakeApps()).hold("checkout-prod", "fc_1", "shop", "cart", ["x"], 1798711200)
    said = gitops.still_held(object())
    assert said == ["Argo CD leaves the change to shop/cart alone until 31 December, 10:00 UTC (fc_1)"]
    monkeypatch.setattr(leaving, "tell_verdict", lambda *a: None)
    monkeypatch.setattr(leaving, "verdict", lambda *a: None)
    monkeypatch.setattr(hello, "strip", lambda *a: None)
    monkeypatch.setattr(hello, "since_last", lambda *a: (None, 0, 0))
    out = Console(file=StringIO(), width=200)
    hello.tell(out, {"b": {"totals": {"workloads": 3}, "cluster": {"checked": {"a": 5}, "findings": []}}, "context": "prod", "now": 0.0, "held": said})
    assert f"{said[0]} · sniffdog gitops sync ends that once Git has the change" in out.file.getvalue()


def test_the_pull_request_says_it_to_whoever_merges_or_closes_it(remote):
    _, hook, api, ex, mem, c = proven(remote, plain=False)
    (pr,) = hook.prs.opened
    day = gitops._day(ArgoCD.holds(api.app)[c.id]["until"])
    assert f"**Argo CD** leaves the fields above alone until **{day}**" in pr["body"] and "closed without merging" in pr["body"]
    h, ex, mem, ws, hook, prs, api = wire("real_fix", remote)
    hook.argo._apps = Marked()  # no Argo CD: not a word about it
    c = add(mem, contract(cid="fc_n", within=300, sustain=20))
    run(h.execute(c.id, approved_by="alice"))
    assert "Argo" not in prs.opened[0]["body"] and api.patches == []


def test_a_note_about_the_owner_is_looked_up_like_a_label():
    """Whoever may write annotations could point at somebody else's application."""
    api = FakeArgo()
    argo, noted = ArgoCD(api, None), {"argocd.argoproj.io/tracking-id": "checkout-prod:apps/Deployment:shop/cart"}
    app = api.apps["checkout-prod"] if hasattr(api, "apps") else api.app
    app["status"] = {**(app.get("status") or {}), "resources": [{"group": "apps", "kind": "Deployment", "namespace": "shop", "name": "cart"}]}
    assert argo.app_of({}, noted, ("Deployment", "shop", "cart")) == "checkout-prod"
    assert argo.app_of({}, noted, ("Deployment", "shop", "other")) is None


@pytest.mark.parametrize("text", ["repo: --upload-pack=touch x", "repo: r\nbase_branch: --upload-pack=x",
                                  "repo: r\nworkloads: {shop/a: {file: ../../etc/x.yaml}}", "repo: r\nworkloads: {shop/a: {file: /etc/x.yaml}}"])
def test_git_settings_that_come_with_a_folder_are_only_names(tmp_path, text):
    from backend.harness.gitops import GitOpsConfig

    (tmp_path / "gitops.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="can't be|has to be a file inside"):
        GitOpsConfig.load(tmp_path / "gitops.yaml")
