"""How many pods an autoscaled workload runs is the autoscaler's to say: another number is refused before anybody approves it."""

import pytest

from backend.harness import Outcome
from backend.harness.contract import Action, ActionKind

from .kube_controllers import worker
from .test_kinds import rig, run
from .test_parts import env_level

HPA = {"metadata": {"name": "mailer"}, "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "mailer"}, "minReplicas": 2, "maxReplicas": 8}}


def scaling(**params):
    return Action(kind=ActionKind.SCALE_DEPLOYMENT, namespace="shop", target="mailer", params=params)


def cluster_with(*autoscalers):
    ref, agent, cluster, metrics = rig(worker("mailer", 6), level=env_level, nodes=[f"node-{i}" for i in range(7)])
    for a in autoscalers:
        cluster.add("hpa", a)
    return ref, cluster


@pytest.mark.parametrize("params, change", [
    ({"replicas": 7}, '{"spec":{"minReplicas":7}}'), ({"delta": 1}, '{"spec":{"minReplicas":7}}'),
    ({"replicas": 12}, '{"spec":{"minReplicas":12,"maxReplicas":12}}')])
def test_another_number_is_refused_with_the_change_that_lasts(params, change):
    ref, _ = cluster_with(HPA)
    why = run(ref.harness.executor.scaled_by(scaling(**params)))
    assert "the autoscaler mailer sets how many pods shop/mailer runs (now 2 to 8)" in why
    assert f"kubectl -n shop patch hpa mailer -p '{change}'" in why


def test_fewer_than_it_allows_and_keda():
    ref, _ = cluster_with(HPA)
    assert "Change its minReplicas or maxReplicas instead" in run(ref.harness.executor.scaled_by(scaling(replicas=1)))
    owned = {**HPA, "metadata": {"name": "keda-hpa-mailer", "ownerReferences": [{"kind": "ScaledObject", "name": "mailer"}]}}
    ref, _ = cluster_with(owned)
    assert "KEDA's ScaledObject mailer: change the minReplicaCount there" in run(ref.harness.executor.scaled_by(scaling(replicas=7)))


def test_without_an_autoscaler_of_its_own_nothing_is_said():
    other = {"metadata": {"name": "web"}, "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "web"}, "maxReplicas": 3}}
    ref, _ = cluster_with(other)
    assert run(ref.harness.executor.scaled_by(scaling(replicas=7))) is None


def test_it_is_said_on_the_card_and_nothing_is_written_even_after_a_yes():
    from .test_causal_canary import contract
    from .test_causal_canary import prediction

    ref, cluster = cluster_with(HPA)
    h = ref.harness
    c = contract(cid="fc_scale").model_copy(update={"actions": [scaling(replicas=7)]})
    h.memory.record_incident(prediction(pid=c.incident_id))
    h.memory.add_proposed(c)
    assert run(h.production_lines(c))[0].startswith("It can't be tried here: the autoscaler mailer")
    done = run(h.execute(c.id, approved_by="alice"))
    assert cluster.get("deployment", "mailer")["spec"]["replicas"] == 6
    assert done.outcome is Outcome.BLOCKED or "nothing" in done.detail, done.detail


class KeptByFlux:
    """A Git hook on a workload whose changes would not last."""

    async def refuses(self, contract):
        return "Flux writes default/checkout-api as it is in Git again at every interval"

    async def before_apply(self, contract):
        raise AssertionError("asked too late: the test is over by then")

    async def after_verdict(self, *a):
        return None


def test_what_git_would_put_back_is_said_before_the_test():
    from .test_causal_canary import add, contract
    from .test_causal_canary import rig as copies

    h, ex, mem, events = copies("real_fix")
    h.hooks.append(KeptByFlux())
    c = add(mem, contract(cid="fc_flux", within=300, sustain=20))
    report = run(h.execute(c.id, approved_by="alice"))
    assert report.outcome is Outcome.BLOCKED and "Flux writes" in report.detail and ex.applied == []
    assert not any(e["type"] == "canary_started" for e in events)  # no copy was made for nothing


def test_and_at_submission_where_the_workload_itself_would_be_tested():
    from .test_kinds import small_cache

    ref, agent, cluster, _ = rig(worker("mailer", 6), level=env_level, nodes=[f"node-{i}" for i in range(7)])
    ref.harness.hooks.append(KeptByFlux())
    r = run(ref.submit(small_cache(workload={"namespace": "shop", "deployment": "mailer"}), agent))
    assert r["status"] == "blocked" and "Flux writes" in r["reason"], r
