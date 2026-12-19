"""Approving a change that cannot be tested on a copy changes production: no path does that without saying so."""

import pytest

from backend.harness.referee import Refused
from backend.harness.wording import change_lines

from .test_object_changes import CHANGES, cluster_with_objects, state
from .test_resolved import run
from .test_rollback import executor, referee, submission


def submitted():
    cluster = cluster_with_objects()
    ref, agent, cluster = referee(cluster)
    r = run(ref.submit(submission(service={"name": "checkout", "selector": {"app": "checkout"}}), agent))
    return ref, cluster, r["submission_id"]


def test_an_approver_that_did_not_say_it_changes_production_is_refused():
    ref, cluster, sid = submitted()
    with pytest.raises(Refused, match="changes the deployment|production itself"):
        run(ref.approve(sid, "alice"))
    assert not cluster.writes and ref.view(sid)["outcome"] == "awaiting_approval"
    assert run(ref.approve(sid, "alice", changes_production=True))["production_touched"] is True


def test_the_slack_button_sends_the_person_to_a_terminal(monkeypatch):
    from sniffdog import backends, slack

    class Backend:
        def referee_view(self, sid):
            return {"on_copy": False, "words": "waiting for approval", "sentence": "Waiting."}

        def referee_approve(self, sid, **kw):
            raise AssertionError("approved from a chat button")

    monkeypatch.setattr(backends, "get_backend", lambda: Backend())
    said = slack.direct_refusal(Backend(), "sub_1")
    assert said and "sniffdog referee approve sub_1" in said


def test_the_team_sign_off_says_that_it_changes_production():
    from sniffdog import ask_person

    ref, _, sid = submitted()
    contract = ref.harness.memory.get_attempt(ref._row(sid)["contract_id"]).contract.model_dump(mode="json")
    said = ask_person.signoff_question({"contract": contract, "author": "bits"})
    assert "changes production" in said and "tested on copies first" not in said
    assert change_lines(contract)[0].strip() in said


def test_the_terminal_ui_shows_the_change_and_how_it_runs():
    from sniffdog import tui

    ref, _, sid = submitted()
    contract = ref.harness.memory.get_attempt(ref._row(sid)["contract_id"]).contract.model_dump(mode="json")
    title, body, ok = tui.approval_words({"id": "fc_1", "fix_class": "x", "workload": "shop/checkout"}, contract)
    assert "selector becomes app=checkout" in body and "can't be tested on a copy" in body and ok == "Apply it"
    _, body, ok = tui.approval_words({"id": "fc_2", "fix_class": "x", "workload": "shop/checkout"}, {"actions": []})
    assert ok == "Approve and test" and "The test starts at once" in body


def test_a_config_map_a_cron_job_reads_is_shared():
    cluster = cluster_with_objects()
    cluster.add("cronjob", {"metadata": {"name": "nightly"}, "spec": {"jobTemplate": {"spec": {"template": {
        "metadata": {"labels": {}}, "spec": {"containers": [{"name": "c", "envFrom": [
            {"configMapRef": {"name": "checkout-config"}}]}]}}}}}})
    with pytest.raises(Exception, match="cronjob nightly also reads"):
        run(executor(cluster).prepare_action(CHANGES["configmap"]))
    cluster.forbidden.add("cronjob")
    with pytest.raises(Exception, match="cannot tell"):
        run(executor(cluster).prepare_action(CHANGES["configmap"]))
    assert state(cluster, "configmap")["POOL_SIZE"] == "1"


@pytest.mark.parametrize("line", ["pass: 3 of 5 checks", "cert: x509: unknown authority",
                                  "cache key: user:42 not found", "session: expired for user 7"])
def test_log_prose_is_left_readable(line):
    from backend.harness.masking import mask_text

    assert mask_text(line, random=False) == line


@pytest.mark.parametrize("line", ["STRIPE_KEY=sk_live_hunter2", "DB_PASS=hunter2", "password: hunter2"])
def test_assignments_in_logs_are_still_hidden(line):
    from backend.harness.masking import mask_text

    assert "hunter2" not in mask_text(line, random=False)


def test_a_person_reads_resolved_apart_from_the_outcome():
    from rich.console import Console

    from backend.harness.collab import Workspace
    from sniffdog.ui import outcome_card

    from .test_resolved import broken, contract, harness, patch
    from backend.harness import FixMemory

    cluster, mem = broken(), FixMemory()
    h = harness(cluster, mem)
    c = contract(mem, patch(image="a:2"))
    result = run(h.execute(c.id, approved_by="alice")).to_dict()
    console = Console(width=200, record=True)
    outcome_card(console, c.id, result, "confirmed")
    assert "resolved: yes" in console.export_text()
    ws = Workspace(mem)
    assert ws.fix(ws.ensure_user("alice"), c.id)["resolved"]["resolved"] is True


def test_the_question_before_a_canary_never_claims_a_copy_it_cannot_promise():
    from sniffdog.agent import Session, _describe_contract

    class Broken:
        def fix(self, cid):
            raise RuntimeError("no such fix")

    said = _describe_contract(Session(backend=Broken()), "fc_x")
    assert "may change the deployment itself" in said
