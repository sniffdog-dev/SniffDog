"""A fix that asks for what is there already, and one that an agent takes back itself."""

import pytest

from backend.harness import referee as R
from backend.harness.container_patch import same_container
from backend.harness.contract import ContainerPatch
from sniffdog import guard_context, lessons
from sniffdog.cli import app
from typer.testing import CliRunner



@pytest.mark.parametrize("change, same", [
    ({"image": "shop/checkout:1"}, True), ({"image": "shop/checkout:2"}, False),
    ({"env": {"POOL": "5"}}, True), ({"env": {"POOL": "6"}}, False), ({"env": {"GONE": None}}, True), ({"env": {"POOL": None}}, False),
    ({"resources": {"limits": {"memory": "1024Mi"}}}, True), ({"resources": {"limits": {"memory": "1Gi", "cpu": "1000m"}}}, True),
    ({"resources": {"limits": {"memory": "1025Mi"}}}, False), ({"resources": {"requests": {"cpu": "100m"}}}, False),
    ({"args": ["--fast"]}, True), ({"args": []}, False),
])
def test_what_is_there_already_is_told_from_a_change(change, same):
    from backend.harness.container_patch import apply_container_patch

    now = {"containers": [{"name": "app", "image": "shop/checkout:1", "args": ["--fast"], "env": [{"name": "POOL", "value": "5"}, {"name": "B", "value": "x"}],
                           "resources": {"limits": {"memory": "1Gi", "cpu": "1"}}}]}
    then = apply_container_patch(now, ContainerPatch(container="app", **change))
    assert same_container(now["containers"][0], then["containers"][0]) is same


def test_an_agent_that_takes_a_fix_back_is_not_a_person_who_said_no(monkeypatch):
    assert R.WITHDRAWN == guard_context.WITHDRAWN
    told = []

    class Backend:
        def referee_reject(self, sid, reason):
            told.append(reason)
            return {}

    from sniffdog import referee_cli

    monkeypatch.setattr(referee_cli, "_env", lambda: (Backend(), None, lambda f: f()))
    monkeypatch.setattr(referee_cli, "_card", lambda *a: None)
    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    CliRunner().invoke(app, ["referee", "reject", "sub_1", "--reason", "replaced"])
    monkeypatch.setattr("sniffdog.cli._can_prompt", lambda: True)
    CliRunner().invoke(app, ["referee", "reject", "sub_1", "--reason", "too risky"])
    assert told == ["withdrawn by the agent: replaced", "too risky"]
    assert R._turned_down("rejected by ana: withdrawn by the agent: replaced") == "Withdrawn: replaced"
    assert R._turned_down("rejected by ana: too risky") == "Rejected: rejected by ana: too risky"


def test_nothing_is_learned_from_a_fix_that_was_taken_back():
    row = {"id": "fc_1", "evidence": "human", "outcome": "rejected", "recurred_count": 0, "finished_at": 5.0, "proposed_at": 4.0,
           "contract": '{"actions": [{"kind": "patch_container", "namespace": "shop", "target": "web", "container_patch": {"container": "app", '
                       '"image": "web:2"}}]}', "detail": '{"detail": "rejected by ana: %s"}'}
    assert "declined by a person: too risky" in lessons._lesson({**row, "detail": row["detail"] % "too risky"}, None).text
    assert lessons._lesson({**row, "detail": row["detail"] % "withdrawn by the agent: replaced"}, None) is None
