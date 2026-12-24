"""A year of fixes on one machine or in one team: what is asked for is found, and nothing gets slow."""

import time

from backend.harness.collab import Workspace
from backend.harness.contract import Evidence, Outcome
from backend.harness.memory import FixMemory

from .test_strict_clusters import fix


def test_the_fixes_of_a_quiet_service_are_found_behind_a_thousand_newer_ones():
    now = [1000.0]
    memory = FixMemory(":memory:", clock=lambda: now[0])
    ws = Workspace(memory, clock=lambda: now[0])
    me = ws.ensure_user("ana")
    quiet, busy = fix("fc_quiet"), fix("fc_busy")
    quiet.actions[0] = quiet.actions[0].model_copy(update={"target": "billing"})
    memory.add_proposed(quiet)
    memory.record_outcome(quiet.id, Outcome.CONFIRMED, Evidence.CAUSAL, {})
    for i in range(1200):
        now[0] += 1
        memory.add_proposed(busy.model_copy(update={"id": f"fc_busy{i}"}))
    assert [f["id"] for f in ws.fixes(me, service="shop/billing")] == ["fc_quiet"]
    assert [f["id"] for f in ws.fixes(me, status="confirmed", limit=5)] == ["fc_quiet"]
    assert [f["id"] for f in ws.fixes(me, limit=3)] == ["fc_busy1199", "fc_busy1198", "fc_busy1197"]
    assert ws.fixes(me, service="shop/nothing") == []


def test_an_incident_is_noted_quickly_after_thousands_of_fixes():
    now = [1000.0]
    memory = FixMemory(":memory:", clock=lambda: now[0])

    def incident(name, i):
        return {"id": f"inc_{name}_{i}", "failure_type": "oom", "entity_id": f"k8s:shop/{name}", "entity_name": name, "root_cause": "memory",
                "evidence": ["OOMKilled"]}
    for i in range(3000):
        name = "web" if i % 1000 == 0 else f"svc{i % 50}"
        memory.record_incident(incident(name, i))
        c = fix(f"fc_{i}").model_copy(update={"incident_id": f"inc_{name}_{i}", "source": "runbook"})  # those ship when they are proven
        memory.add_proposed(c)
        memory.record_outcome(c.id, Outcome.CONFIRMED, Evidence.CAUSAL, {})
    now[0] += 86400
    began = time.perf_counter()
    _, again = memory.record_incident(incident("web", "new"))
    assert time.perf_counter() - began < 0.1
    assert sorted(again) == ["fc_0", "fc_1000", "fc_2000"]  # only its own, not the other 2,997
