"""`sniffdog referee`: connect an agent in one step, and read every verdict as a card that leads with the answer."""

import json

import pytest
from typer.testing import CliRunner

from sniffdog import agent as agent_mod
from sniffdog import backends as b
from sniffdog.cli import app


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("SNIFFDOG_MEMORY_DB", str(tmp_path / "mem.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_CHECKPOINT_DB", str(tmp_path / "ckpt.sqlite3"))
    monkeypatch.setenv("SNIFFDOG_USER", "alice")
    monkeypatch.setenv("SNIFFDOG_HARNESS_EXECUTOR", "simulated")
    monkeypatch.delenv("SNIFFDOG_SERVER_URL", raising=False)
    monkeypatch.delenv("SNIFFDOG_TOKEN", raising=False)
    monkeypatch.delenv("SNIFFDOG_PROMETHEUS_URL", raising=False)
    monkeypatch.setattr(b, "HOME", tmp_path / "home")
    monkeypatch.setattr(b, "CREDENTIALS", tmp_path / "home" / "credentials.json")
    monkeypatch.setattr(agent_mod, "HOME", tmp_path / "home")
    return tmp_path


def cli(*args, input_=None):
    return CliRunner().invoke(app, ["referee", *args], input=input_)


def fix_file(tmp_path, **over):
    body = {"workload": {"namespace": "shop", "deployment": "checkout"},
            "change": [{"container": "app", "env": {"POOL": "20"}}],
            "claim": {"metric": "error_rate", "direction": "down"}, **over}
    p = tmp_path / "fix.json"
    p.write_text(json.dumps(body), encoding="utf-8")
    return p


def test_connect_prints_ready_to_paste_setup(workspace):
    r = cli("connect", "bits")
    assert r.exit_code == 0, r.output
    assert "agent:bits" in r.output
    assert "claude mcp add sniffdog -- sniffdog mcp --agent bits" in r.output
    assert "sniffdog referee submit" in r.output


def test_a_submission_reads_as_a_card_that_leads_with_the_state(workspace):
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace)), "--agent", "bits")
    assert r.exit_code == 0, r.output
    assert "sub_" in r.output and "proposed by" in r.output and "bits" in r.output
    assert "not touched" in r.output
    sid = next(w for w in r.output.split() if w.startswith("sub_"))
    status = cli("status", sid.strip(".,"))
    assert status.exit_code == 0 and ("Waiting for a person" in status.output or "Blocked" in status.output)
    assert "sniffdog referee approve" in status.output or "Blocked" in status.output


def test_a_bad_submission_says_what_to_fix(workspace):
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace, claim={"metric": "vibes", "direction": "down"})), "--agent", "bits")
    assert r.exit_code == 1 and "unknown metric 'vibes'" in r.output and "error_rate" in r.output


def test_submitting_needs_a_connected_agent(workspace):
    r = cli("submit", str(fix_file(workspace)), "--agent", "ghost")
    assert r.exit_code == 1 and "sniffdog referee connect ghost" in r.output


def test_the_scorecard_lists_each_agent(workspace):
    cli("connect", "bits")
    cli("submit", str(fix_file(workspace)), "--agent", "bits")
    r = cli("scorecard")
    assert r.exit_code == 0 and "agent:bits" in r.output


def test_the_mcp_server_offers_the_referee_tools(workspace):
    import asyncio

    from sniffdog.mcp import build_server

    cli("connect", "bits")
    server = build_server(b.get_backend(), agent="bits")
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert {"submit_fix", "get_verdict", "scorecard"} <= names
    assert not {n for n in names if "approve" in n or "promote" in n}  # agents never approve their own fixes


def test_every_tool_and_every_input_says_what_it_is(workspace):
    """An agent only has the schema to go by: an input without a description is filled in by guessing."""
    import asyncio

    from sniffdog.mcp import build_server

    tools = [t.model_dump(by_alias=True) for t in
             asyncio.run(build_server(b.get_backend(), agent="bits", team_tools=False).list_tools())]
    assert len(tools) >= 23
    bare = [f"{t['name']}.{name}" for t in tools for name, v in (t["inputSchema"].get("properties") or {}).items()
            if not (v.get("description") or "").strip()]
    assert bare == [] and all((t.get("description") or "").strip() for t in tools)


def test_the_plugin_agent_registers_itself_the_first_time_it_submits(workspace):
    """Claude Code with the plugin on a new machine: nobody ran `sniffdog referee connect claude`, and nobody
    should have to. Installing the plugin is the connection."""
    import asyncio

    from sniffdog.mcp import LazyBackend, build_server

    server = build_server(LazyBackend(b.get_backend), agent="claude")
    asyncio.run(server.call_tool("submit_fix", {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"POOL": "20"}}],
        "claim": {"metric": "error_rate", "direction": "down"}}))
    assert "agent:claude" in cli("scorecard").output
    # a script naming an agent nobody connected is still told so: a typo must not invent an agent
    assert cli("submit", str(fix_file(workspace)), "--agent", "cluade").exit_code == 1


def test_the_referee_is_reachable_from_the_chat(workspace, capsys):
    from sniffdog.cli import _slash
    from sniffdog.ui import CHANGES, SLASH_COMMANDS

    assert "/scorecard" in SLASH_COMMANDS and "/verdict" in SLASH_COMMANDS
    assert "referee_scorecard" not in CHANGES  # reading the scorecard is shown as a read, never as a change
    cli("connect", "bits")
    r = cli("submit", str(fix_file(workspace)), "--agent", "bits")
    sid = next(w for w in r.output.split() if w.startswith("sub_")).strip(".,")
    assert _slash(None, "/verdict", sid) is None
    assert _slash(None, "/scorecard", "") is None
    out = capsys.readouterr().out
    assert sid in out and "agent:bits" in out


def test_connecting_an_agent_prints_setup_for_claude_code_and_for_any_other_mcp_client(workspace):
    r = cli("connect", "bits")
    assert r.exit_code == 0, r.output
    assert "/plugin install sniffdog@sniffdog" in r.output
    assert "claude mcp add sniffdog -- sniffdog mcp --agent bits" in r.output
    config = r.output[r.output.index('{\n    "mcpServers"'):]
    config = json.JSONDecoder().raw_decode(config)[0]["mcpServers"]["sniffdog"]
    assert config["command"].lower().endswith(("sniffdog", "sniffdog.exe")) and config["args"] == ["mcp", "--agent", "bits"]


def test_connecting_again_prints_the_setup_again(workspace):
    """Whoever lost the text runs the command again; and with the plugin, "claude" is connected before anybody typed this."""
    for name in ("bits", "bits", "Bits Agent", "bits-agent"):
        r = cli("connect", name)
        assert r.exit_code == 0 and "sniffdog mcp --agent bits" in r.output, r.output


def test_team_settings_without_the_addon_are_said_to_the_agent(workspace, monkeypatch):
    """The plugin has a team address and agent key, but Sniffdog Team is not installed: the agent is told, in
    the server's instructions and in what it submits, so it can tell the person instead of failing silently."""
    import asyncio

    from sniffdog import addons
    from sniffdog.mcp import LazyBackend, build_server, team_notice

    monkeypatch.setattr(addons, "team", lambda: None)
    notice = team_notice(("https://team.sniffdog.dev/t/t_abcdefghij", "sdg_agentkey"))
    assert notice and "sniffdog team install" in notice
    assert team_notice(None) is None
    server = build_server(LazyBackend(b.get_backend), agent="claude", notice=notice)
    assert "sniffdog team install" in server.instructions
    result = asyncio.run(server.call_tool("submit_fix", {
        "workload": {"namespace": "shop", "deployment": "checkout"},
        "change": [{"container": "app", "env": {"POOL": "20"}}],
        "claim": {"metric": "error_rate", "direction": "down"}}))
    assert "sniffdog team install" in json.dumps(result, default=str)


class ProvenFix:
    """A backend holding one fix a copy test proved, waiting to be promoted."""

    def __init__(self, **view) -> None:
        self.view = {"outcome": "confirmed", "on_copy": True, "promotion": None, **view}
        self.promoted = []

    def referee_view(self, sid):
        return {"submission_id": sid, "agent": "agent:bits", "sentence": "Proven.", "words": "proven",
                "guardrails": {}, "production_touched": False, **self.view}

    def referee_contract(self, sid):
        return {"actions": [{"kind": "patch_container", "target": "checkout", "namespace": "shop",
                             "container_patch": {"container": "app", "env": {"POOL": "20"}}}]}

    def referee_promote(self, sid):
        self.promoted.append(sid)
        return {}


def promoting(monkeypatch, fake, *args, answer=None, keyboard=True):
    from sniffdog import cli as cli_mod

    monkeypatch.delenv("SNIFFDOG_UNATTENDED_APPROVE", raising=False)
    monkeypatch.setattr(b, "get_backend", lambda: fake)
    monkeypatch.setattr(cli_mod, "_require_person", lambda action: None)
    monkeypatch.setattr(cli_mod, "_can_prompt", lambda: keyboard)
    return cli("promote", "sub_1", *args, input_=answer)


@pytest.mark.parametrize("answer", ["n\n", "\n"], ids=["no", "just enter"])
def test_promoting_shows_the_change_and_writes_nothing_without_a_yes(monkeypatch, answer):
    fake = ProvenFix()
    r = promoting(monkeypatch, fake, answer=answer)
    assert "POOL=20" in r.output and "not promoted" in r.output, r.output
    assert r.exit_code == 1 and fake.promoted == []


def test_promoting_goes_ahead_once_the_person_says_yes(monkeypatch):
    fake = ProvenFix()
    r = promoting(monkeypatch, fake, answer="y\n")
    assert r.exit_code == 0 and fake.promoted == ["sub_1"], r.output


def test_promoting_in_a_terminal_that_cannot_drop_typed_ahead_keys_asks_for_a_code(monkeypatch):
    from sniffdog import cli as cli_mod

    monkeypatch.setattr(cli_mod, "_code", lambda: "k7")
    fake = ProvenFix()
    assert promoting(monkeypatch, fake, answer="y\n", keyboard=False).exit_code == 1 and fake.promoted == []
    assert promoting(monkeypatch, fake, answer="k7\n", keyboard=False).exit_code == 0 and fake.promoted == ["sub_1"]


def test_promoting_with_yes_asks_nothing(monkeypatch):
    fake = ProvenFix()
    assert promoting(monkeypatch, fake, "--yes").exit_code == 0 and fake.promoted == ["sub_1"]


def test_a_fix_that_cannot_be_promoted_is_not_asked_about(monkeypatch):
    fake = ProvenFix(outcome="refuted")
    r = promoting(monkeypatch, fake)
    assert r.exit_code == 0 and "Promote it?" not in r.output and fake.promoted == ["sub_1"], r.output


def test_a_test_that_could_not_tell_names_the_command_that_settles_it(workspace, monkeypatch):
    """"Test it again on 4 copies a side" did not say how: it took an environment variable, set before the fix was submitted."""
    from backend.harness import Evidence, Outcome, local
    from backend.harness.causal import Judgement, within_luck_words
    from backend.harness.referee import RefereeStore

    from .test_referee import Metrics

    monkeypatch.setattr(local, "NoMetrics", Metrics)
    backend = b.LocalBackend()
    backend.ensure_agent("claude")
    sub = backend.referee_submit(json.loads(fix_file(workspace).read_text()), "claude")
    sid, plan = sub["submission_id"], sub["copies"]
    with pytest.raises(b.CLIError, match="Only a test that could not tell"):
        backend.referee_again(sid, 4)
    said = within_luck_words("error_rate", Judgement("inconclusive", 5, effect=0.2, lower=-0.1, upper=0.4, pods=[2, 2], spread=0.3),
                             {**plan, "running": 3})
    backend.memory.record_outcome(sub["contract_id"], Outcome.INCONCLUSIVE, Evidence.CAUSAL, {"detail": f"causal canary: {said}"})
    RefereeStore(backend.memory).update(sid, status="inconclusive")
    ran = []
    monkeypatch.setattr(b.LocalBackend, "referee_approve", lambda self, s, **kw: ran.append(s) or {})
    shown = " ".join(cli("status", sid).output.split())
    assert f"sniffdog referee approve {sid} --copies 4" in shown, shown
    out = cli("approve", sid, "--copies", "4")
    assert out.exit_code == 0, out.output
    [again] = ran
    assert again != sid and backend.referee_view(again)["copies"]["copies"] == 4 and "on 4 copies next to 4 unchanged" in " ".join(out.output.split())
    assert backend.referee_contract(again)["actions"][0]["container_patch"] == backend.referee_contract(sid)["actions"][0]["container_patch"]
    assert backend.harness().causal is None or backend.harness().causal.replicas != 4, "only this one test runs on more copies"
