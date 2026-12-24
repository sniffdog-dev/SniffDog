"""What a stranger found on their first walk: a fix that was only tested is not one that shipped, a warning reaches the person who
decides, and nothing is said to be deleted where nothing was."""

import json

import pytest
from typer.testing import CliRunner

from backend.harness import FixMemory, receipts
from backend.harness.contract import Evidence, Outcome
from sniffdog import guard_context, lessons, ui
from sniffdog.referee_cli import _known_already

from .harness_helpers import contract, prediction

HOUR = 3600.0


class Clock:
    now = 1_790_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def memory(tmp_path):
    clock = Clock()
    mem = FixMemory(tmp_path / "memory.sqlite3", clock=clock)
    mem.clock = clock
    yield mem
    mem.close()


def proven(mem, cid, evidence=Evidence.CAUSAL, incident="p1"):
    c = contract(cid=cid, incident=incident, source="agent").model_copy(update={"source_ref": "agent:claude"})
    mem.add_proposed(c)
    mem.record_outcome(cid, Outcome.CONFIRMED, evidence, {"detail": "causal canary: fine"})
    return mem.get_attempt(cid)


def test_a_fix_that_was_only_tested_does_not_come_back(memory):
    memory.record_incident(prediction(pid="p1"))
    proven(memory, "fc_1")
    memory.clock.now += HOUR
    assert memory.record_incident(prediction(pid="p2"))[1] == [] and memory.get_attempt("fc_1").recurred_count == 0


def test_one_that_shipped_does_and_the_fix_it_belongs_to_is_told(memory):
    memory.record_incident(prediction(pid="p1"))
    proven(memory, "fc_1")
    proven(memory, "fc_1-p", Evidence.CANARY)
    memory.clock.now += HOUR
    assert memory.record_incident(prediction(pid="p2"))[1] == ["fc_1"]
    assert memory.get_attempt("fc_1").recurred_count == memory.get_attempt("fc_1-p").recurred_count == 1


def test_an_agents_next_idea_is_no_sign_that_the_trouble_is_back(memory):
    memory.record_incident(prediction(pid="p1"))
    proven(memory, "fc_1")
    proven(memory, "fc_1-p", Evidence.CANARY)
    memory.clock.now += HOUR
    assert memory.record_incident({**prediction(pid="ref-0a1b"), "source": "agent"})[1] == []  # made up for a submission that named none
    assert memory.record_incident({**prediction(pid="am-2"), "source": "agent"})[1] == ["fc_1"]  # one that the chat has diagnosed


@pytest.mark.parametrize("promotion", [None, "rejected", "applied"])
def test_what_the_agent_is_taught_about_it(memory, promotion):
    """Records of older versions carry the wrong mark, so it only counts for what shipped."""
    memory.record_incident(prediction(pid="p1"))
    a = proven(memory, "fc_1")
    row = {"id": "fc_1", "evidence": "causal", "outcome": "confirmed", "recurred_count": 1, "finished_at": 5.0, "proposed_at": 4.0,
           "contract": a.contract.model_dump_json(), "detail": "{}"}
    said = lessons._lesson(row, {"id": "sub_1", "promotion": promotion}).text
    assert ("it did not hold" in said) is ("shipped" in said) is (promotion == "applied")


def test_a_receipt_says_shipped_only_when_it_was(memory):
    memory.record_incident(prediction(pid="p1"))
    said = receipts.render_markdown(receipts.build(proven(memory, "fc_1"), None))
    assert "The workload itself was not changed by this test" in said and "Promoted to the workload" not in said
    said = receipts.render_markdown(receipts.build(proven(memory, "fc_1-p", Evidence.CANARY), None))
    assert "Applied to the workload itself, and checked before and after" in said


@pytest.mark.parametrize("ci, direction, says", [
    ([50.2, 60.5], "down", "50.2% to 60.5%"), ([-9.3, 4.1], "down", "9.3% higher to 4.1% lower"), ([-30, -12], "down", "12% to 30%"),
    ([-9.3, 4.1], "up", "9.3% lower to 4.1% higher"), ([-9.3, 4.1], None, "-9.3% to 4.1%")])
def test_an_interval_is_said_in_the_words_of_the_effect(ci, direction, says):
    assert ui._band(ci, direction) == says


def test_a_warning_from_before_the_test_reaches_the_person():
    con = ui.make_console(width=100, record=True, file=open(__import__("os").devnull, "w", encoding="utf-8"))
    _known_already(con, {"objections": ["Too low: with 128Mi, 2 containers\n would have been killed."]})
    assert "Known already: Too low: with 128Mi, 2 containers would have been killed." in con.export_text()
    from sniffdog.ask_person import question

    c = json.loads(contract(cid="fc_1").model_dump_json())
    asked = question({"agent": "claude", "objections": ["Too low: with 128Mi."]}, c)
    assert asked.index("Known already: Too low") < asked.index("It predicts")


def test_nothing_is_called_deleted_where_nothing_was(monkeypatch, tmp_path):
    from sniffdog import cli, telemetry

    monkeypatch.setattr(telemetry, "_file", lambda: tmp_path / "install.json")
    monkeypatch.setattr(telemetry, "unregister", lambda: pytest.fail("there is nothing to ask for"))
    out = CliRunner().invoke(cli.app, ["unregister", "--yes"])
    assert out.exit_code == 0 and "Nothing to delete" in out.output


def test_the_list_of_fixes_says_what_each_changes(memory, monkeypatch, tmp_path):
    memory.record_incident(prediction(pid="p1"))
    proven(memory, "fc_1")
    monkeypatch.setattr(guard_context, "_memory_path", lambda: str(tmp_path / "memory.sqlite3"))
    assert guard_context.changes(["fc_1", "fc_2"]).keys() == {"fc_1"} and guard_context.changes(["fc_1"])["fc_1"]


@pytest.mark.parametrize("metric, now, other, says", [
    ("restart_count", 17.9, 0.0, "18 restarts with the change, none without it"), ("restart_count", 1.0, 2.0, "1 restart with the change, 2 without it"),
    ("error_rate", 12.34, 0.4, "error rate 12.3% with the change, 0.4% without it"), ("p99_latency", 812.0, 180.4, "p99 latency 812 ms with the change, 180 ms without it"),
    ("readiness_failures", 3.0, None, "readiness failures 3 with the change, unknown without it")])
def test_harm_is_said_as_a_person_would(metric, now, other, says):
    from backend.harness.wording import harm_words

    assert harm_words(metric, now, other) == says


def test_a_fix_and_the_step_that_shipped_it_are_one_row():
    from sniffdog.cli import _one_row_each

    rows = [{"id": "fc_2", "status": "aborted"}, {"id": "fc_1-p2", "status": "confirmed"}, {"id": "fc_1-p", "status": "failed_to_apply"},
            {"id": "fc_1", "status": "confirmed"}, {"id": "fc_0-p", "status": "confirmed"}]  # of the last one only the step is on this page
    assert [(r["id"], r.get("step")) for r in _one_row_each(rows)] == [("fc_2", None), ("fc_1", "confirmed"), ("fc_0-p", None)]
