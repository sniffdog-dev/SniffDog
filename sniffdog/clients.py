"""How each coding agent is told about Sniffdog's server: the file, its format, and what it has to say there.

From the clients' own documentation, December 2026. They differ in where the file is, in what a server entry must contain, in
what the server gets of the person's environment, and in how long a server may take to start and a call to answer. Claude Code
has the plugin instead.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

NAMES = {"claude": "Claude Code", "claude-code": "Claude Code", "cursor": "Cursor", "vscode": "VS Code", "vs-code": "VS Code",
         "copilot": "VS Code", "windsurf": "Windsurf", "codex": "Codex", "gemini": "Gemini CLI", "gemini-cli": "Gemini CLI"}


@dataclass(frozen=True)
class Setup:
    client: str
    where: str  # the file, or "" for a command to run
    text: str  # what goes into the file, or the command
    note: str = ""


def agent_name(given: str | None) -> str | None:
    """The name fixes are recorded under, from what a person typed into the plugin's option: "Claude Code" is claude-code.
    An option that was emptied, or that the client left unfilled, is claude; no --agent at all stays none."""
    if given is None:
        return None
    if given.strip().startswith("${"):
        return "claude"
    plain = re.sub("[\u0300-\u036f]", "", unicodedata.normalize("NFKD", given.strip().removeprefix("agent:").casefold()))
    name = re.sub(r"[^a-z0-9._-]+", "-", plain.replace("'", "")).strip("-._")
    return name[:39].rstrip("-._") or "claude"


def program() -> str:
    """Sniffdog's full path: an editor started from the desktop often does not have a terminal's PATH."""
    found = shutil.which("sniffdog") or (sys.argv[0] if Path(sys.argv[0]).stem == "sniffdog" else "")
    return str(Path(found).absolute()) if found else "sniffdog"


def environment(given: dict[str, str] | None = None) -> dict[str, str]:
    """What the server has to be given: the kubeconfig a terminal names here, which an editor would not know, and ``given``."""
    named = os.getenv("KUBECONFIG", "")
    return {**({"KUBECONFIG": named} if named else {}), **(given or {})}


def _quoted(word: str) -> str:
    return f'"{word}"' if re.search(r"[^\w@%+=:,./\\-]", word) else word


def _json(value) -> str:
    """Letters as they are: people read this, and TOML refuses what JSON makes of an emoji."""
    return json.dumps(value, ensure_ascii=False)


def setups(name: str, env: dict[str, str] | None = None, *, home: Path | None = None) -> list[Setup]:
    """The setup for every client but Claude Code, under this agent name."""
    home, command, args = home or Path.home(), program(), ["mcp", "--agent", name]
    config = Path(os.getenv("APPDATA") or home / "AppData" / "Roaming") if os.name == "nt" else Path(
        os.getenv("XDG_CONFIG_HOME") or home / ".config")

    def entry(**more) -> str:
        server = {"type": "stdio", "command": command, "args": args, **({"env": env} if env else {}), **more}
        lines = [f"      {_json(k)}: {_json(v)}" for k, v in server.items()]
        return '{\n  "mcpServers": {\n    "sniffdog": {\n' + ",\n".join(lines) + "\n    }\n  }\n}"

    codex = ["[mcp_servers.sniffdog]", f"command = {_json(command)}", f"args = {_json(args)}",
             *([f"env = {{ {', '.join(f'{k} = {_json(v)}' for k, v in env.items())} }}"] if env else []),
             "startup_timeout_sec = 30", "tool_timeout_sec = 600"]  # Codex's own limits are 10 and 60 seconds
    gemini = ["gemini", "mcp", "add", "--scope", "user", *(x for k, v in (env or {}).items() for x in ("-e", f"{k}={v}")),
              "sniffdog", command, *args]
    return [Setup("Cursor", str(home / ".cursor" / "mcp.json"), entry()),
            Setup("VS Code", str(Path(os.getenv("COPILOT_HOME") or home / ".copilot") / "mcp-config.json"), entry(tools=["*"]),
                  'before VS Code 1.143: .vscode/mcp.json, with "servers" in place of "mcpServers"'),
            Setup("Windsurf", str(config / "devin" / "mcp_config.json"), entry(), 'Cascade opens it: MCP menu, "Open MCP config file"'),
            Setup("Codex", str(Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml"), "\n".join(codex)),
            Setup("Gemini CLI", "", " ".join(_quoted(w) for w in gemini))]
