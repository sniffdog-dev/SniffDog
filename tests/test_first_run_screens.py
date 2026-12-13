"""Flaws seen in the frames of the second recorded first run."""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_forecaster_loads_without_printing_the_runtimes_hardware_warnings(tmp_path, monkeypatch, capfd):
    """The warning is written by native code while onnxruntime is imported, before its log level can be set."""
    (tmp_path / "onnxruntime.py").write_text(
        "import os\n"
        "os.write(2, b'[W:onnxruntime:Default, device_discovery.cc:95] Skipping pci_bus_id\\n')\n"
        "from types import SimpleNamespace\n"
        "GraphOptimizationLevel = SimpleNamespace(ORT_ENABLE_ALL=1)\n"
        "set_default_logger_severity = lambda level: None\n"
        "SessionOptions = lambda: SimpleNamespace()\n"
        "InferenceSession = lambda *a, **k: object()\n", encoding="utf-8")
    from backend.harness import forecast

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    model = next(c for c in vars(forecast).values() if isinstance(c, type) and "session" in vars(c))
    monkeypatch.setattr(model, "_session", None)
    model.session()
    sys.modules.pop("onnxruntime", None)
    assert "pci_bus_id" not in capfd.readouterr().err


def test_a_long_tool_call_stays_on_one_line(monkeypatch):
    from sniffdog import cli, ui

    console = ui.make_console(record=True, width=80)
    monkeypatch.setattr(cli, "console", console)
    cli._tool_line("promql_query", {"query": 'container_memory_working_set_bytes{namespace="shop",pod=~"checkout-.*"} '
                                             '/ on(pod) kube_pod_container_resource_limits{namespace="shop"}'})
    lines = console.export_text().strip().splitlines()
    assert len(lines) == 1 and lines[0].endswith("…"), lines


def test_the_installers_messages_fit_an_ordinary_terminal():
    for name, call in (("install.sh", r'^\s*say "(.*)"$'), ("install.ps1", r'^\s*Write-Host "(.*)"$')):
        text = (ROOT / "sniffdog-landing" / "public" / name).read_text(encoding="utf-8")
        closing = text[text.index("Sniffdog is installed"):]
        long = [s for s in re.findall(call, closing, re.M) if len(s) > 80]
        assert not long, (name, long)
