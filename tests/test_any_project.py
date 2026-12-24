"""Agents and hooks start Sniffdog in somebody's project, with whatever that project puts on Python's path."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from .pretend import command

ROOT = str(Path(__file__).parents[1])


@pytest.mark.parametrize("module,args,says", [("sniffdog.cli", ["--version"], "sniffdog 0."), ("sniffdog.guard", [], '"deny"')])
def test_a_project_with_a_package_called_backend(tmp_path, module, args, says):
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "__init__.py").write_text("")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), ROOT]), "SNIFFDOG_HOME": str(tmp_path / "home"),
           "KUBECONFIG": str(tmp_path / "none"), "SNIFFDOG_TELEMETRY": "off"}
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "cwd": str(tmp_path),
             "tool_input": {"command": "kubectl -n shop set image deploy/web app=web:2"}}
    # -P: as the installed programs start, without the current folder on the path. Not `-m`: the release is compiled modules,
    # and Python does not start those that way
    exe, *rest = command(module)
    ran = subprocess.run([exe, "-P", *rest, *args], input=json.dumps(event).encode(), capture_output=True, env=env,
                         cwd=tmp_path, timeout=60)
    assert ran.returncode == 0 and says in ran.stdout.decode(), ran.stderr.decode()[-400:]
