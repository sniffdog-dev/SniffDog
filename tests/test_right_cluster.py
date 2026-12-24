"""A fix is tested and shipped on the cluster it was proposed on, never on the one a terminal happens to be connected to."""

import pytest

from backend.harness import kube
from sniffdog import backends as b

from .test_ask_person import FIX, measured  # noqa: F401
from .test_referee_cli import workspace  # noqa: F401


@pytest.fixture
def on(monkeypatch):
    """Connect this machine to a cluster: (its own id, the name its context has)."""
    def connect(ident: str, name: str) -> None:
        monkeypatch.setattr(kube, "cluster_id", lambda *a, **k: ident)
        monkeypatch.setattr(kube, "cluster_label", lambda *a, **k: name or "in-cluster")
        monkeypatch.setattr(kube, "current_context", lambda *a, **k: name)
    return connect


@pytest.fixture
def desk(measured, on, monkeypatch):  # noqa: F811
    """A fix submitted on staging. What would run is written down instead of being run."""
    on("id-staging", "staging")
    backend, ran = b.LocalBackend(), []
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX, "claude")["submission_id"]
    monkeypatch.setattr(b.LocalBackend, "_referee", lambda self, op: ran.append(op) or {})
    return backend, sid, ran


@pytest.mark.parametrize("do", ["referee_approve", "referee_promote"])
def test_it_does_not_run_on_another_cluster(desk, on, do):
    backend, sid, ran = desk
    on("id-production", "production")
    with pytest.raises(b.CLIError) as no:
        getattr(backend, do)(sid)
    said = str(no.value)
    assert "proposed for the cluster staging" in said and "connected to the cluster production" in said and "Nothing was changed" in said
    assert ran == [] and backend.referee_view(sid)["outcome"] == "awaiting_approval"  # it still waits, for the right place
    on("id-staging", "staging")
    getattr(backend, do)(sid)
    assert len(ran) == 1


@pytest.mark.parametrize("command", ["approve", "promote"])
def test_nobody_is_asked_about_a_fix_that_belongs_elsewhere(desk, on, command, monkeypatch):
    from typer.testing import CliRunner

    from sniffdog import cli

    backend, sid, ran = desk
    monkeypatch.setattr(b, "get_backend", lambda: backend)
    monkeypatch.setattr(cli, "_require_person", lambda *a, **k: None)
    on("id-production", "production")
    said = CliRunner().invoke(cli.app, ["referee", command, sid], input="y\n")
    words = " ".join((said.output + str(said.exception or "")).split())
    assert "proposed for the cluster staging" in words and "?" not in words and "Testing" not in words, words
    assert said.exit_code != 0 and ran == []


def test_two_clusters_with_one_name_are_two_clusters(desk, on):
    backend, sid, _ = desk
    on("id-other", "staging")
    assert "another cluster that is also called staging" in backend.wrong_cluster(sid)


def test_one_cluster_under_two_names_is_one_cluster(desk, on):
    backend, sid, _ = desk
    on("id-staging", "arn:aws:eks:eu-west-1:1:cluster/staging")
    assert backend.wrong_cluster(sid) == ""


def test_a_fix_from_an_older_version_goes_by_the_name(desk, on):
    backend, sid, _ = desk
    cid = backend._referee_read(lambda r: r._row(sid))["contract_id"]
    backend.memory.annotate(cid, "made_for", None)  # 0.4.1 kept only the context's name
    backend.memory.annotate(cid, "cluster", "staging")
    assert backend.wrong_cluster(sid) == ""
    on("id-production", "production")
    assert "proposed for the cluster staging" in backend.wrong_cluster(sid)
    on("", "")  # in a cluster, or without a kubeconfig: nothing to compare
    assert backend.wrong_cluster(sid) == ""


def test_sniffdogs_own_plan_is_bound_to_its_cluster_too(measured, on):  # noqa: F811
    on("id-staging", "staging")
    backend = b.LocalBackend()
    plan = backend.plan(backend.report_incident("shop", "checkout", "oom", "it runs out of memory"))
    cid = plan["proposals"][0]["contract"]["id"]
    on("id-production", "production")
    with pytest.raises(b.CLIError, match="proposed for the cluster staging"):
        backend.review(cid, approve=True)
    assert backend.memory.get_attempt(cid).status == "proposed"
    assert backend.review(cid, approve=False, reason="not needed")["outcome"] == "rejected"  # saying no is possible from anywhere


def test_the_agents_test_process_says_why_nothing_started(desk, on, monkeypatch, capsys):
    from sniffdog import ask_person, connect

    backend, sid, ran = desk
    monkeypatch.setattr(connect, "apply_saved", lambda: None)
    monkeypatch.setattr(b, "get_backend", lambda: backend)
    on("id-production", "production")
    assert ask_person.run_approved(sid) == 1 and ran == []
    assert "proposed for the cluster staging" in capsys.readouterr().out
