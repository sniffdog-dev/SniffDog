"""Each verdict records which version of the workload it was reached on."""

import asyncio
from types import SimpleNamespace

from backend.harness.executors import K8sDeploymentExecutor
from backend.harness.workload import version_of

from .harness_helpers import RealishExecutor, contract
from .test_harness_loop import Rig

APP = {"name": "app", "image": "x:1", "resources": {"limits": {"memory": "512Mi"}}}
SIDE = {"name": "side", "image": "y:2", "resources": {}}


def run(coro):
    return asyncio.run(coro)


class Versioned(RealishExecutor):
    async def workload_version(self, namespace, name):
        return f"{namespace}/{name}/{self.state[(namespace, name)]['memory_mb']}"


class Unreadable(RealishExecutor):
    async def workload_version(self, namespace, name):
        raise RuntimeError("the API server went away")


def test_version_ignores_container_order():
    assert version_of([APP, SIDE]) == version_of([SIDE, APP])
    assert len(version_of([APP])) == 12


def test_version_changes_with_image_or_resources():
    assert version_of([APP]) != version_of([{**APP, "image": "x:2"}])
    assert version_of([APP]) != version_of([{**APP, "resources": {"limits": {"memory": "1Gi"}}}])


def test_version_ignores_everything_else_about_a_container():
    assert version_of([APP]) == version_of([{**APP, "env": [{"name": "A", "value": "1"}]}])


def _finish(executor, behaviour="heals"):
    rig = Rig(behaviour, executor=executor)
    executor._on_apply = rig._on_apply
    rig.add(contract(cid="fc_v"))
    run(rig.harness.execute("fc_v", approved_by="alice"))
    return rig.memory.get_attempt("fc_v")


def test_a_verdict_records_the_version_left_running():
    assert _finish(Versioned()).detail["workload_version"] == "default/checkout-api/640"  # the fix was kept
    assert _finish(Versioned(), "ignores").detail["workload_version"] == "default/checkout-api/512"  # rolled back


def test_no_version_when_the_executor_cannot_tell():
    assert "workload_version" not in _finish(RealishExecutor()).detail


def test_an_unreadable_workload_never_costs_the_verdict():
    att = _finish(Unreadable())
    assert att.outcome.value == "confirmed" and "workload_version" not in att.detail


def _k8s(containers):
    def read(name, namespace):
        if containers is None:
            raise RuntimeError("404")
        return {"spec": {"template": {"spec": {"containers": containers}}}}

    return K8sDeploymentExecutor(SimpleNamespace(read_namespaced_deployment=read))


def test_the_kubernetes_executor_reads_the_version():
    assert run(_k8s([APP, SIDE]).workload_version("shop", "checkout")) == version_of([APP, SIDE])
    assert run(_k8s(None).workload_version("shop", "checkout")) is None
