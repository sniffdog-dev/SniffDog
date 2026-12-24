"""What a person approved is the most that may happen, and what could not be removed is never called removed. The program is the real
one, against a pretend cluster."""

import asyncio
import threading
import time

import pytest

from backend.harness.contract import FixContract
from backend.harness.copies import NOT_NOW
from backend.harness.referee import Referee, Refused
from sniffdog import backends

from .test_first_hour import FIX_PAYMENTS, connected, shop, view_only  # noqa: F401


def own_fix(backend):
    """A fix of Sniffdog's own planning, not of another agent."""
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"]
    contract = FixContract.model_validate(backend.referee_contract(sid)).model_copy(update={"id": "fc_own", "source": "runbook"})
    backend.referee_reject(sid, "replaced")
    backend.memory.add_proposed(contract)
    backend._made_here(contract.id)
    return contract


def run(backend, contract):
    h = backend.harness()

    async def go():
        try:
            return await h.execute(contract.id, approved_by="me")
        finally:
            await h.aclose()
            backend._harness = None
    return asyncio.run(go())


def image(cluster):
    return cluster.get("apps/v1", "deployments", "payments", "shop")["spec"]["template"]


def test_refused_copies_never_become_a_change_of_production(connected):  # noqa: F811
    """This account may patch Deployments and not create any: the copies are refused, the workload itself could be changed."""
    connected.may = lambda verb, group, resource, ns: view_only(verb, group, resource, ns) or (verb, resource) == ("patch", "deployments")
    backend = backends.LocalBackend()
    contract, before = own_fix(backend), str(image(connected))
    report = run(backend, contract)
    assert report.status == "held" and report.reasons == [NOT_NOW] and "the test copies were refused" in report.detail
    assert str(image(connected)) == before and backend.memory.get_attempt(contract.id).status == "proposed"
    assert "nothing would start" in backend.how_it_runs(contract.id)[0]
    connected.may = lambda *a: True  # the right is there now: the same fix starts, on copies
    assert backend.how_it_runs(contract.id) == []


@pytest.mark.parametrize("told, runs", [("two_arm", False), ("part_first", False), ("whole", True), (None, True)])
def test_a_test_goes_no_further_than_what_was_approved(connected, monkeypatch, told, runs):  # noqa: F811
    """Between the question and the start, a volume was added: copies are not safe any more, and it has one pod."""
    backend = backends.LocalBackend()
    contract, before = own_fix(backend), str(image(connected))
    if told:
        backend.memory.annotate(contract.id, "told", told)
    h = type(backend.harness())

    async def whole(self, contract, snapshots, copies=None):
        return None, "verification: before/after (it writes to a volume)"

    started = []

    async def baseline(self, s):
        started.append(True)
        return {"result": "held", "detail": "far enough"}
    monkeypatch.setattr(h, "_choose_design", whole)
    monkeypatch.setattr(h, "_f_baseline", baseline)
    report = run(backend, contract)
    assert bool(started) is runs and str(image(connected)) == before
    if not runs:
        assert report.status == "held" and "can't be done any more: it writes to a volume. Nothing was changed" in report.detail


def test_a_submission_that_this_account_may_not_test_keeps_waiting(connected):  # noqa: F811
    connected.may = view_only  # Kubernetes' built-in role `view`
    backend = backends.LocalBackend()
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"]
    referee = Referee(backend.harness(), workspace=backend.ws)
    with pytest.raises(Refused, match="cannot patch resource.*Nothing was started, and the fix still waits"):
        asyncio.run(referee.approve(sid, "me"))
    assert referee.store.get(sid)["status"] == "awaiting_approval"


def interrupted(connected, monkeypatch):  # noqa: F811
    """A test whose copies could not be deleted when it was stopped."""
    backend = backends.LocalBackend()
    backend.ensure_agent("claude")
    sid = backend.referee_submit(FIX_PAYMENTS, "claude")["submission_id"]
    deployments = connected.objects[("apps/v1", "deployments")]

    def approve():
        try:
            backend.referee_approve(sid)
        except BaseException:  # noqa: BLE001
            pass

    test = threading.Thread(target=approve)
    test.start()
    until = time.monotonic() + 30
    while len(deployments) < 4 and time.monotonic() < until:
        time.sleep(0.05)
    connected.fault = lambda method, path: "cut" if method == "DELETE" else None
    assert backends.stop_tests()
    test.join(15)
    connected.fault = None
    return sid, deployments


def test_copies_that_could_not_be_removed_are_said_and_removed_later(connected, monkeypatch):  # noqa: F811
    sid, deployments = interrupted(connected, monkeypatch)
    path = backends.LocalBackend().memory_path
    assert len(deployments) == 4 and backends.left_over(path) == "copies"
    said = backends.LocalBackend().referee_view(sid)["sentence"]
    assert "copies are still there" in said and "arms removed" not in said
    (done,) = backends.LocalBackend().recover_interrupted()
    assert done["recovered"] and done["detail"] == "test copies removed"
    assert len(deployments) == 2 and backends.left_over(path) == ""


def test_what_ran_on_another_cluster_is_not_cleaned_up_on_this_one(connected, monkeypatch):  # noqa: F811
    _, deployments = interrupted(connected, monkeypatch)
    monkeypatch.setattr(backends.LocalBackend, "wrong_cluster", lambda self, cid: "another one")
    asked = len(connected.asked)
    (left,) = backends.LocalBackend().recover_interrupted()
    assert not left["recovered"] and left["elsewhere"] and "it ran on the cluster" in left["detail"]
    assert len(deployments) == 4 and not [a for a in connected.asked[asked:] if a[0] == "DELETE"]
    assert backends.LocalBackend().recover_interrupted() == []  # said once a day
    monkeypatch.undo()


@pytest.mark.parametrize("target, resource", [("web", "deployments"), ("statefulset/db", "statefulsets"), ("daemonset/agent", "daemonsets")])
def test_the_right_that_is_asked_for_is_the_one_it_needs(target, resource):
    from backend.harness import rights

    assert rights.for_change([{"kind": "patch_container", "target": target}], False) == [("patch", resource, "apps")]
    assert rights.for_change([{"kind": "scale_deployment", "target": target}], False) == [("patch", f"{resource}/scale", "apps")]
    assert rights.for_change([{"kind": "patch_service", "target": target}], False) == [("patch", "services", "")]
