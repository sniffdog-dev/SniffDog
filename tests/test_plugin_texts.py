"""The plugin's skills and its investigator name only what the program has: tools, their inputs and fields, commands, metrics and
options. They are instructions to an agent: a wrong name here is a step it can't take."""

import asyncio
import json
import re

import pytest

from backend.harness.cases import ASKED
from backend.harness.prometheus import DEFAULT_QUERIES
from backend.harness.referee import Submission
from sniffdog import guard, mcp
from sniffdog import guard_context as C
from sniffdog.backends import LocalBackend

from .test_docs_name_real_things import PLUGIN, ROOT, TEAM, TEAM_OPTIONS, TREE, commands_in
from .test_guard_mcp import records  # noqa: F401

TEXTS = {p.relative_to(PLUGIN).as_posix(): p.read_text(encoding="utf-8")
         for p in (*sorted((PLUGIN / "skills").glob("*/SKILL.md")), *sorted((PLUGIN / "agents").glob("*.md")))}
CODE = "\n".join(p.read_text(encoding="utf-8") for d in ("sniffdog", "backend") for p in (ROOT / d).rglob("*.py"))


@pytest.fixture(scope="module")
def tools() -> dict[str, dict]:
    server = mcp.build_server(LocalBackend(), agent="claude", agent_key=False, team_tools=True)
    listed = asyncio.run(server.list_tools())
    return {t.name: (getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}).get("properties", {})
            for t in getattr(listed, "tools", listed)}


@pytest.mark.parametrize("name", TEXTS)
def test_every_name_in_a_skill_is_a_tool_an_input_or_a_field(name, tools):
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", TEXTS[name]))
    unknown = {n for n in named if n not in tools and not re.search(rf"\b{n}\b", CODE)}
    assert not unknown, f"{name} names {sorted(unknown)}"


@pytest.mark.parametrize("name", TEXTS)
def test_every_command_in_a_skill_exists(name):
    for command, options in commands_in(TEXTS[name]):
        if command == "?tools":  # "so the sniffdog tools load"
            continue
        assert not command.startswith("?"), f"{name}: sniffdog {command[1:]}"
        known = TREE.get(command, set()) | (TEAM_OPTIONS if command in TEAM else set())
        assert set(options) <= known, f"{name}: sniffdog {command} {sorted(set(options) - known)}"


def test_every_skill_a_skill_sends_to_exists():
    skills = {p.parent.name for p in (PLUGIN / "skills").glob("*/SKILL.md")}
    for name, text in TEXTS.items():
        assert set(re.findall(r"/sniffdog:([a-z-]+)", text)) <= skills, name


def test_the_investigator_may_use_every_tool_it_is_told_to(tools):
    text = TEXTS["agents/investigator.md"]
    given = set(re.findall(r"mcp__plugin_sniffdog_sniffdog__([a-z_]+)", text))
    told = {n for n in re.findall(r"`([a-z]+(?:_[a-z]+)+)`", text) if n in tools}
    assert given <= set(tools) and told <= given, sorted(told - given)
    assert not given & {"submit_fix", "ask_person", "sandbox_submit", "remember"}  # it only looks


def test_the_example_of_a_fix_is_one_the_tool_takes(tools):
    example = json.loads(re.search(r"```json\n(.*?)```", TEXTS["skills/prove-fix/SKILL.md"], re.S)[1])
    assert set(example) <= set(tools["submit_fix"])
    assert example["incident"]["reason"] in ASKED and example["claim"]["metric"] in DEFAULT_QUERIES
    Submission(**{k: v for k, v in example.items() if k in Submission.model_fields})


def test_the_metrics_in_the_table_exist():
    table = re.findall(r"^\| [^|]+ \| ([^|]+) \| `(?:up|down)` \|$", TEXTS["skills/prove-fix/SKILL.md"], re.M)
    named = {m for row in table for m in re.findall(r"`([a-z0-9_]+)`", row)}
    assert len(named) >= 6 and named <= set(DEFAULT_QUERIES), sorted(named - set(DEFAULT_QUERIES))


def test_setup_names_the_options_by_the_titles_people_see():
    titles = [re.sub(r" \(Team plan\)$", "", o["title"]) for o in
              json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["userConfig"].values()]
    missing = [t for t in titles if t not in TEXTS["skills/setup/SKILL.md"]]
    assert not missing, missing


# ── the program is older than the plugin ──

@pytest.fixture
def plugin(records, monkeypatch, tmp_path):  # noqa: F811
    root = tmp_path / "a plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))

    def version(text: str) -> str:
        (root / ".claude-plugin" / "plugin.json").write_text(text, encoding="utf-8")
        out = guard.session_start({"hook_event_name": "SessionStart", "source": "startup", "session_id": "s1"})
        return (out or {}).get("hookSpecificOutput", {}).get("additionalContext", "")
    return version


def test_a_program_older_than_the_plugin_is_said_once_a_week(plugin, monkeypatch):
    monkeypatch.setattr("sniffdog.__version__", "0.4.1")
    first = plugin('{"version": "0.5.0"}')
    assert "is 0.4.1, older than the plugin (0.5.0)" in first and "running the installer" in first
    assert "older than the plugin" not in plugin('{"version": "0.5.0"}')
    assert "older than the plugin (0.10.0)" in plugin('{"version": "0.10.0"}')  # by number, and another version is another message


@pytest.mark.parametrize("text", ['{"version": "0.4.1"}', '{"version": "0.4.0"}', "{}", "not json", "[]", '{"version": null}'])
def test_nothing_is_said_otherwise(plugin, monkeypatch, text):
    monkeypatch.setattr("sniffdog.__version__", "0.4.1")
    said = plugin(text)
    assert "older than the plugin" not in said and "Sniffdog is active" in said


def test_the_check_costs_nothing_without_the_plugin(records, monkeypatch):  # noqa: F811
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(C, "announced", lambda: pytest.fail("nothing to look up"))
    assert guard._older_than_the_plugin() == ""
