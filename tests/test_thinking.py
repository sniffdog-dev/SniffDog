"""One thinking and effort choice for the whole model chain, mapped to what each provider and model accepts."""

from sniffdog.llm import LLMConfig
from sniffdog.thinking import choice, plan

BIND = {"prefix_mismatch_behavior": "drop_block"}
BETA = ["thinking-binding-controls-2026-08-01"]


def test_the_choice_is_saved_with_the_chain_and_defaults_to_today(tmp_path):
    assert (LLMConfig().thinking, LLMConfig().effort) == ("off", "default")
    LLMConfig(chain=["anthropic:claude-sonnet-5-5"], thinking="adaptive", effort="high").save(tmp_path / "llm.json")
    cfg = LLMConfig.load(tmp_path / "llm.json")
    assert (cfg.thinking, cfg.effort, cfg.chain) == ("adaptive", "high", ["anthropic:claude-sonnet-5-5"])


def test_the_environment_overrides_the_saved_choice_and_nonsense_is_ignored():
    cfg = LLMConfig(thinking="between", effort="low")
    assert choice({}, cfg) == ("between", "low")
    assert choice({"SNIFFDOG_AGENT_THINKING": "on", "SNIFFDOG_AGENT_EFFORT": "max"}, cfg) == ("adaptive", "max")
    assert choice({"SNIFFDOG_AGENT_THINKING": "loud", "SNIFFDOG_AGENT_EFFORT": "huge"}, cfg) == ("between", "low")


def test_off_on_each_claude_model_is_the_lowest_setting_that_model_accepts():
    assert plan("anthropic:claude-haiku-5-5", "off", "default").kwargs == {"thinking": {"type": "disabled"}}
    assert plan("anthropic:claude-sonnet-4-6", "off", "default").kwargs == {"thinking": {"type": "disabled"}}
    assert plan("anthropic:claude-sonnet-5-5", "off", "default").kwargs == {"thinking": {"type": "between_tools"}}
    for model in ("claude-opus-5-5", "claude-fable-5-2", "claude-mythos-5-1"):
        p = plan(f"anthropic:{model}", "off", "default")
        assert p.kwargs == {"thinking": {"type": "adaptive", "block_binding": BIND}, "betas": BETA}, model
        assert "always thinks" in p.says
    assert plan("anthropic:claude-fable-5", "off", "default").kwargs == {"thinking": {"type": "adaptive"}}


def test_between_steps_exists_only_on_sonnet_5_5_and_others_say_what_they_do_instead():
    assert plan("anthropic:claude-sonnet-5-5", "between", "default").kwargs["thinking"] == {"type": "between_tools"}
    p = plan("anthropic:claude-haiku-5-5", "between", "default")
    assert p.kwargs["thinking"] == {"type": "disabled"} and "off" in p.says


def test_adaptive_survives_a_rewritten_history_where_the_model_supports_it():
    p = plan("anthropic:claude-sonnet-5-5", "adaptive", "default")
    assert p.kwargs == {"thinking": {"type": "adaptive", "block_binding": BIND}, "betas": BETA}
    assert plan("anthropic:claude-opus-4-8", "adaptive", "default").kwargs == {"thinking": {"type": "adaptive"}}
    old = plan("anthropic:claude-haiku-4-5-20251001", "adaptive", "default")  # extended thinking only
    assert old.kwargs["thinking"]["type"] == "enabled" and old.kwargs["thinking"]["budget_tokens"] < 4096


def test_an_unknown_model_gets_no_thinking_parameters_and_says_so():
    p = plan("anthropic:claude-something-9", "adaptive", "max")
    assert p.kwargs == {} and "unknown" in p.says
    assert plan("local:bloodhound", "adaptive", "high").kwargs == {}


def test_every_current_claude_model_builds_with_the_saved_choice(monkeypatch, tmp_path):
    from sniffdog import llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    monkeypatch.delenv("SNIFFDOG_AGENT_EFFORT", raising=False)
    monkeypatch.setattr(llm.LLMConfig, "path", staticmethod(lambda: tmp_path / "llm.json"))
    for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"):
        m = llm.build_model(f"anthropic:{model}")
        m._get_request_payload("hi")  # LangChain refuses settings it knows a model rejects, here
    llm.LLMConfig(thinking="adaptive", effort="medium").save()
    m = llm.build_model("anthropic:claude-opus-5-5")
    payload = m._get_request_payload("hi")
    assert payload["thinking"]["type"] == "adaptive" and payload["output_config"]["effort"] == "medium"


def test_thinking_in_chat_sets_the_choice_and_asks_for_a_rebuild(tmp_path, monkeypatch, capsys):
    from sniffdog import cli, llm

    monkeypatch.setattr(llm, "HOME", tmp_path)
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    assert cli._slash(None, "/thinking", "adaptive high") == "rebuild"
    assert (llm.LLMConfig.load().thinking, llm.LLMConfig.load().effort) == ("adaptive", "high")
    assert cli._slash(None, "/thinking", "between") == "rebuild"  # effort stays as it was
    assert (llm.LLMConfig.load().thinking, llm.LLMConfig.load().effort) == ("between", "high")
    assert cli._slash(None, "/thinking", "sideways") is None  # nothing changes; the choices are listed
    assert "off, between, adaptive" in " ".join(capsys.readouterr().out.split())
