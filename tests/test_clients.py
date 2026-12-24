"""The setup `sniffdog referee connect` prints for each coding agent: in that client's own format, for this machine."""

import json
import shlex
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sniffdog import clients
from sniffdog.cli import app

from .test_referee_cli import workspace  # noqa: F401

PROGRAM = "/Users/zoë ß/.local/bin/sniffdog"


@pytest.fixture(autouse=True)
def machine(monkeypatch, tmp_path):
    for name in ("KUBECONFIG", "CODEX_HOME", "COPILOT_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setattr(clients.shutil, "which", lambda name: PROGRAM)
    monkeypatch.setattr(clients.Path, "home", lambda: tmp_path)
    return tmp_path


def setup(client, **kw):
    return next(s for s in clients.setups("me", **kw) if s.client == client)


@pytest.mark.parametrize("client,file", [("Cursor", ".cursor/mcp.json"), ("VS Code", ".copilot/mcp-config.json")])
def test_clients_with_a_json_file(machine, client, file):
    s = setup(client, env={"KUBECONFIG": r"C:\k\prod.yaml"})
    server = json.loads(s.text)["mcpServers"]["sniffdog"]
    assert Path(s.where) == machine / file
    assert Path(server["command"]) == Path(PROGRAM).absolute() and server["args"] == ["mcp", "--agent", "me"]
    assert server["type"] == "stdio" and server["env"] == {"KUBECONFIG": r"C:\k\prod.yaml"}
    assert server.get("tools") == (["*"] if client == "VS Code" else None)  # without it VS Code offers none of them


def test_windsurf_reads_the_folder_its_settings_are_in(machine, monkeypatch):
    s = setup("Windsurf")
    assert Path(s.where).name == "mcp_config.json" and Path(s.where).parent.name == "devin"
    assert json.loads(s.text)["mcpServers"]["sniffdog"]["type"] == "stdio" and "env" not in json.loads(s.text)["mcpServers"]["sniffdog"]


def test_codex_gets_time_to_start_and_to_answer(machine):
    s = setup("Codex", env={"KUBECONFIG": r"C:\k\prod.yaml"})
    server = tomllib.loads(s.text)["mcp_servers"]["sniffdog"]
    assert Path(s.where) == machine / ".codex/config.toml"
    assert Path(server["command"]) == Path(PROGRAM).absolute() and server["env"] == {"KUBECONFIG": r"C:\k\prod.yaml"}  # it hands on nothing else
    assert server["startup_timeout_sec"] >= 30 and server["tool_timeout_sec"] >= 300


@pytest.mark.parametrize("path", [r"C:\Users\Zoë Müller\kube конфиг.yaml", "/home/日本/🦊 & co/it's.yaml"])
def test_any_path_arrives_as_it_is(path):
    env = {"KUBECONFIG": path}
    assert tomllib.loads(setup("Codex", env=env).text)["mcp_servers"]["sniffdog"]["env"] == env
    for client in ("Cursor", "VS Code", "Windsurf"):
        assert json.loads(setup(client, env=env).text)["mcpServers"]["sniffdog"]["env"] == env
    assert path in setup("Cursor", env=env).text.replace("\\\\", "\\")  # and a person can read it
    assert f'"KUBECONFIG={path}"' in setup("Gemini CLI", env=env).text


def test_gemini_is_set_up_for_the_person_not_for_one_folder(machine):
    words = shlex.split(setup("Gemini CLI", env={"KUBECONFIG": "/k/prod"}).text.replace("\\", "/"))
    assert words[:7] == ["gemini", "mcp", "add", "--scope", "user", "-e", "KUBECONFIG=/k/prod"]
    assert words[7] == "sniffdog" and words[8].endswith("bin/sniffdog") and words[9:] == ["mcp", "--agent", "me"]


def test_the_kubeconfig_a_terminal_names_goes_along(monkeypatch):
    assert clients.environment() == {}
    monkeypatch.setenv("KUBECONFIG", "/k/prod")
    assert clients.environment({"A": "1"}) == {"KUBECONFIG": "/k/prod", "A": "1"}


def _printed(name):
    r = CliRunner().invoke(app, ["referee", "connect", name], env={"COLUMNS": "400"})
    assert r.exit_code == 0, r.output
    return r.output


def test_an_agent_named_after_its_client_gets_that_setup_and_no_other(workspace):  # noqa: F811
    out = _printed("codex")
    assert "[mcp_servers.sniffdog]" in out and "tool_timeout_sec" in out
    assert "/plugin install" not in out and "mcpServers" not in out and "fix.json" not in out
    assert "sniffdog referee connect <cursor, vscode, windsurf, codex or gemini>" in out


def test_any_other_name_gets_all_of_them(workspace):  # noqa: F811
    out = _printed("bits")
    for part in ("/plugin install sniffdog@sniffdog", "Cursor: in ", "VS Code: in ", "Windsurf: in ", "Codex: in ", "gemini mcp add --scope user",
                 "sniffdog referee submit fix.json --agent bits", "only a person can approve"):
        assert part in out, part
    assert out.count('"mcpServers"') == 2 + out.count('in place of "mcpServers"')  # Cursor and Windsurf share one block


@pytest.mark.parametrize("typed,name", [
    ("claude", "claude"), ("Claude Code", "claude-code"), (" My@Home ", "my-home"), ("Zoë's Größe", "zoes-grosse"), ("", "claude"), ("日本", "claude"),
    ("${user_config.agent_name}", "claude"), ("agent:bits", "bits"), ("x" * 80, "x" * 39), (None, None)])
def test_the_agent_can_be_called_anything(typed, name):
    """A name with a capital, a space or an umlaut in the plugin's option used to make every submission fail."""
    from backend.harness.collab import normalize_handle

    assert clients.agent_name(typed) == name
    if name:
        assert normalize_handle(name) == name
