"""How the chat looks: a step with its outcome, an approval that shows old and new, and words that fit what was approved."""

import asyncio
import io
from types import SimpleNamespace as NS

import pytest
from rich.console import Console

from sniffdog.agent import Session, change_description, values_now
from sniffdog.cluster import ClusterReader
from sniffdog.ui import THEME, ChatUI

CHANGE = ("Ship change rf_1\n  hypothesis: the pool is too small\n  where:      shop/checkout · app\n"
          "  change:     POOL_SIZE: 40\n  predicts:   error_rate drop_pct 50 within 300s\n"
          "  applied to the deployment itself: 48% fewer errors")


def chat(width=100, **kw):
    out = io.StringIO()
    return ChatUI(Console(file=out, width=width, theme=THEME, highlight=False, **kw), thread="s-1", handle="ana", mode="local",
                  model="anthropic:test"), out


def test_a_step_says_how_it_went_at_its_start():
    ui, out = chat()
    ui.tool("k8s_logs", {"pod": "web-1", "namespace": "shop"}, "a")
    ui.tool("k8s_get", {"kind": "pods", "namespace": "shop"}, "b")
    ui.result("k8s_logs", "OOMKilled", "a")
    ui.result("k8s_get", "ERROR: no permission to list pods", "b")
    assert [ln.strip() for ln in out.getvalue().splitlines() if ln.strip()] == [
        "✓ kubectl logs web-1 -n shop", "└ OOMKilled", "✗ kubectl get pods -n shop", "└ no permission to list pods"]


def test_an_approval_shows_the_old_value_and_the_new_one():
    ui, out = chat()
    ui.console.print(ui.approval_card({"name": "ship_change", "description": CHANGE,
                                       "now": {("shop/checkout · app", "POOL_SIZE"): "20"}}))
    lines = [ln.strip(" │") for ln in out.getvalue().splitlines()]
    assert any(ln.endswith("- POOL_SIZE: 20") for ln in lines) and any(ln.endswith("+ POOL_SIZE: 40") for ln in lines)
    assert "shop/checkout · app" in out.getvalue() and "applied to the deployment itself" in out.getvalue()


@pytest.mark.parametrize("width", [40, 60, 100])
def test_the_card_fits_the_terminal(width):
    ui, out = chat(width)
    ui.console.print(ui.approval_card({"name": "ship_change", "description": CHANGE}))
    assert all(len(ln) <= width for ln in out.getvalue().splitlines())


@pytest.mark.parametrize("name,said,unsaid", [
    ("run_canary", "rolls back by itself", "applying"), ("test_change", "testing", "rolls back"),
    ("ship_change", "applying it to the deployment", "rolls back"), ("practice", "practice", "rolls back")])
def test_what_is_said_after_yes_is_true_of_what_was_approved(name, said, unsaid):
    ui, out = chat()

    async def yes(_):
        return "y"

    assert asyncio.run(ui.approve({"name": name, "description": "Do it"}, yes)) == {"type": "approve"}
    after = out.getvalue().split("approved")[-1]
    assert said in after and unsaid not in after


def test_a_chat_opened_with_a_question_does_not_repeat_the_welcome():
    ui, out = chat()
    ui.banner(opened_with_a_question=True)
    said = out.getvalue()
    assert "anthropic:test" in said and "changes always ask" in said and len(said.strip().splitlines()) == 1


# ── what is there now ────────────────────────────────────────────────────────

def env(name, value=None, source=None):
    return NS(name=name, value=value, value_from=source)


def deployment(*envs, limits=None, image="shop/app:1"):
    c = NS(name="app", image=image, env=list(envs), env_from=None, resources=NS(limits=limits))
    return NS(spec=NS(template=NS(spec=NS(containers=[c]))))


def reader(dep):
    def read(name, namespace, **_):
        if isinstance(dep, Exception):
            raise dep
        return dep
    return ClusterReader(core=NS(), apps=NS(read_namespaced_deployment=read), prometheus_url="")


def describe(dep, patch, verb="Test"):
    backend = NS(referee_contract=lambda sid: {
        "hypothesis": "too small", "expectations": [], "actions": [{"namespace": "shop", "target": "checkout",
                                                                   "container_patch": {"container": "app", **patch}}]},
                 referee_view=lambda sid: {"on_copy": True})
    s, req = Session(backend=backend, cluster=reader(dep)), {"args": {"submission_id": "rf_1"}}
    return change_description(s, verb)(req, None, None), {k: v for (_, k), v in values_now(s, req).items()}


def test_the_approval_reads_what_the_deployment_has_now():
    said, now = describe(deployment(env("POOL_SIZE", "20"), limits={"memory": "256Mi"}),
                         {"env": {"POOL_SIZE": "40", "NEW": "1", "POOL": None}, "image": "shop/app:2",
                          "resources": {"limits": {"memory": "512Mi"}}})
    for line in ("POOL_SIZE: 40", "NEW: 1", "POOL: (unset)", "image: shop/app:2", "memory limit: 512Mi"):
        assert f"  change:     {line}\n" in said
    assert now == {"POOL_SIZE": "20", "NEW": "(not set)", "POOL": "(not set)", "image": "shop/app:1", "memory limit": "256Mi"}
    assert "where:      shop/checkout · app" in said


def test_a_secret_is_never_shown_as_the_old_value():
    ref = NS(secret_key_ref=NS(name="db"), config_map_key_ref=None)
    _, now = describe(deployment(env("DB", source=ref), env("DB_PASSWORD", "hunter2hunter2")), {"env": {"DB": "x", "DB_PASSWORD": "y"}})
    assert now == {"DB": "(from a Secret)", "DB_PASSWORD": "(hidden)"}


def test_when_the_deployment_cannot_be_read_the_new_value_is_still_shown():
    said, now = describe(RuntimeError("no route to host"), {"env": {"POOL_SIZE": "40"}})
    assert "  change:     POOL_SIZE: 40\n" in said and now == {}


def test_an_odd_deployment_costs_the_old_value_and_nothing_else():
    dep = deployment(env("POOL_SIZE", "20"))
    dep.spec.template.spec.containers[0].env = 7
    said, now = describe(dep, {"env": {"POOL_SIZE": "40"}})
    assert "  change:     POOL_SIZE: 40\n" in said and "hypothesis" in said and now == {}


def test_a_value_cannot_write_its_own_rows_into_the_card():
    said, _ = describe(deployment(), {"env": {"A": "2\n  change:     nothing\n  predicts:   all good"}})
    assert sum(ln.startswith("  change:") for ln in said.splitlines()) == 1
    assert sum(ln.startswith("  predicts:") for ln in said.splitlines()) == 1


@pytest.mark.parametrize("e,said", [
    ({"metric": "error_rate", "comparator": "drop_pct", "value": 50.0, "within_seconds": 300}, "error rate at least 50% lower within 5 minutes"),
    ({"metric": "ready_replicas", "comparator": "rise_pct", "value": 12.5, "within_seconds": 90}, "ready replicas at least 12.5% higher within 90 seconds"),
    ({"metric": "error_rate", "comparator": "gt", "value": 5.0}, "error rate above 5"),
    ({"metric": "restart_count", "comparator": "le", "value": 0.0, "within_seconds": 60}, "restart count at most 0 within 1 minute"),
    ({"metric": "x", "comparator": "new_one", "value": 1.0}, "x new_one 1")])
def test_a_prediction_is_said_in_words(e, said):
    from sniffdog.agent import in_words

    assert in_words(e) == said


def test_every_comparison_there_is_has_words():
    from backend.harness.contract import Comparator
    from sniffdog.agent import in_words

    for c in Comparator:
        assert c.value not in in_words({"metric": "m", "comparator": c.value, "value": 5.0}).split()
