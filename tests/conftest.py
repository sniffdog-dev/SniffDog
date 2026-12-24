"""Pytest path setup for local package imports, and a quiet environment for every test."""

import sys
from pathlib import Path

import os
import tempfile

import pytest

# before anything of Sniffdog is imported: a module that reads its folder while loading must not find the real one
os.environ["SNIFFDOG_HOME"] = tempfile.mkdtemp(prefix="sniffdog-tests-")
# nor may a test use a model key of this machine: it costs somebody money
for _name in [n for n in os.environ if n.endswith("_API_KEY")]:
    del os.environ[_name]
# and no test may ever reach the cluster this machine's own kubeconfig names: tests write a kubeconfig of their own. Only the
# tests of a real, disposable cluster (tests/integration) see it, and only when one of these says that there is one
if not any(os.getenv(name) for name in ("SNIFFDOG_TEST_KUBE_CONTEXT", "SNIFFDOG_REQUIRE_CLUSTER", "SNIFFDOG_BREAK_CLUSTER",
                                        "SNIFFDOG_TEST_CHECK_METRICS")):
    os.environ["KUBECONFIG"] = os.path.join(os.environ["SNIFFDOG_HOME"], "no-kubeconfig")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _no_reporting(monkeypatch):
    """Tests never report usage to sniffdog.dev, and never stop at the first-run registration prompt."""
    monkeypatch.setenv("SNIFFDOG_TELEMETRY_URL", "")
    monkeypatch.setenv("SNIFFDOG_TELEMETRY", "off")
    monkeypatch.delenv("SNIFFDOG_EMAIL", raising=False)
    # the test runner has no terminal: approvals are allowed here on purpose (tests of the rule remove this)
    monkeypatch.setenv("SNIFFDOG_UNATTENDED_APPROVE", "1")
    monkeypatch.setenv("SNIFFDOG_KUBE_CONTEXT", "")  # a chat pins its cluster here: undone after each test
    monkeypatch.delenv("SNIFFDOG_CLONE", raising=False)
    # night mode reads the wall clock: off here, so a run after midnight sees what a daytime run sees
    monkeypatch.setenv("SNIFFDOG_NIGHT_MODE", "off")
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_NIGHT_MODE", raising=False)
    from sniffdog import telemetry

    monkeypatch.setattr(telemetry, "registered", lambda: True)


@pytest.fixture(autouse=True)
def _no_cluster(request, monkeypatch, tmp_path):
    """No test finds the clusters of the machine it runs on: one that needs a cluster names its own kubeconfig."""
    if "integration" not in request.node.nodeid:
        monkeypatch.setenv("KUBECONFIG", str(tmp_path / "no-kubeconfig"))


@pytest.fixture(autouse=True)
def _private_learning(monkeypatch, tmp_path):
    """What Sniffdog learns from tests stays in the test's own folder, and nothing learns in the background."""
    from sniffdog.evolve import config as evolve_config

    monkeypatch.setattr(evolve_config, "ROOT", tmp_path / "evolve")
    monkeypatch.setattr(evolve_config, "HARNESS_DIR", tmp_path / "harness")
    monkeypatch.setenv("SNIFFDOG_LEARN_BACKGROUND", "off")



@pytest.fixture(autouse=True)
def _private_records(monkeypatch, tmp_path):
    """Tool-call records and the proactive policy of tests stay in the test's own folder."""
    from sniffdog import attention, toolcheck

    monkeypatch.setattr(toolcheck, "_path", lambda: tmp_path / "toolcheck.json")
    monkeypatch.setattr(attention, "HOME", tmp_path)
    attention._SAID.clear()


@pytest.fixture(autouse=True)
def _private_home(monkeypatch, tmp_path):
    """Nothing a test does reaches this machine's own ~/.sniffdog: its journal, races, calls and notes."""
    from sniffdog import agent, backends, llm

    (tmp_path / "sniffdog-home").mkdir(exist_ok=True)
    monkeypatch.setattr(agent, "HOME", tmp_path / "sniffdog-home")
    monkeypatch.setattr(llm, "HOME", tmp_path / "sniffdog-home")
    monkeypatch.setenv("SNIFFDOG_HOME", str(tmp_path / "sniffdog-home"))
    monkeypatch.setattr(backends, "HOME", tmp_path / "sniffdog-home")
    monkeypatch.setattr(backends, "CREDENTIALS", tmp_path / "sniffdog-home" / "credentials.json")
