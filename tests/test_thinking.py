"""One thinking and effort choice for the whole model chain, mapped to what each provider and model accepts."""

import pytest

from sniffdog.llm import LLMConfig
from sniffdog.thinking import choice, plan

BIND = {"prefix_mismatch_behavior": "drop_block"}
BETA = ["thinking-binding-controls-2026-08-01"]


def test_the_choice_is_saved_with_the_chain_and_defaults_to_today(tmp_path):
    assert (LLMConfig().thinking, LLMConfig().effort) == ("", "")  # nothing chosen yet
    assert choice({}, LLMConfig()) == ("default", "default")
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
        assert p.kwargs["thinking"] == {"type": "adaptive", "block_binding": BIND} and p.kwargs["betas"] == BETA
        assert "always thinks" in p.says
    assert plan("anthropic:claude-fable-5", "off", "default").kwargs["thinking"] == {"type": "adaptive"}


def test_between_steps_exists_only_on_sonnet_5_5_and_others_say_what_they_do_instead():
    assert plan("anthropic:claude-sonnet-5-5", "between", "default").kwargs["thinking"] == {"type": "between_tools"}
    p = plan("anthropic:claude-haiku-5-5", "between", "default")
    assert p.kwargs["thinking"] == {"type": "disabled"} and "off" in p.says


def test_adaptive_survives_a_rewritten_history_where_the_model_supports_it():
    p = plan("anthropic:claude-sonnet-5-5", "adaptive", "default")
    assert p.kwargs["thinking"] == {"type": "adaptive", "block_binding": BIND} and p.kwargs["betas"] == BETA
    assert plan("anthropic:claude-opus-4-8", "adaptive", "default").kwargs["thinking"] == {"type": "adaptive"}
    old = plan("anthropic:claude-haiku-4-5-20251001", "adaptive", "default")  # extended thinking only
    assert old.kwargs["thinking"]["type"] == "enabled" and old.kwargs["thinking"]["budget_tokens"] < 4096


def test_an_unknown_model_gets_no_thinking_parameters_and_says_so():
    p = plan("anthropic:claude-something", "adaptive", "max")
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


def test_a_claude_model_that_thinks_has_room_for_it():
    assert plan("anthropic:claude-haiku-5-5", "off", "default").kwargs.get("max_tokens") is None  # today's 4096
    assert plan("anthropic:claude-opus-5-5", "off", "default").kwargs["max_tokens"] >= 16000
    assert plan("anthropic:claude-sonnet-5-5", "adaptive", "max").kwargs["max_tokens"] >= 32000


def test_claude_effort_is_the_nearest_level_each_model_accepts():
    p = plan("anthropic:claude-sonnet-4-6", "adaptive", "xhigh")  # 4.6 models have no xhigh
    assert p.kwargs["effort"] == "high" and "high effort" in p.says
    p = plan("anthropic:claude-haiku-4-5-20251001", "off", "high")  # no effort setting at all
    assert "effort" not in p.kwargs and "no effort setting" in p.says
    assert plan("anthropic:claude-opus-5-5", "adaptive", "max").kwargs["effort"] == "max"


def test_the_default_mode_leaves_each_provider_its_own_setting():
    for spec in ("openai:gpt-5.5", "groq:openai/gpt-oss-120b", "google:gemini-2.5-flash", "openrouter:x/y"):
        p = plan(spec, "default", "default")
        assert p.kwargs == {} and "default" in p.says, spec
    # Claude keeps today's behaviour: the lowest thinking it accepts
    assert plan("anthropic:claude-haiku-5-5", "default", "default").kwargs == {"thinking": {"type": "disabled"}}


def test_an_effort_alone_applies_and_leaves_the_mode_to_the_model():
    """Seen in review: `--effort high` with no mode chosen sent GPT-5.6 reasoning_effort none."""
    assert plan("openai:gpt-5.6", "default", "high").kwargs == {"reasoning_effort": "high"}
    assert plan("openai:o3", "default", "xhigh").kwargs == {"reasoning_effort": "high"}
    assert plan("openrouter:a/b", "default", "low").kwargs == {"extra_body": {"reasoning": {"effort": "low"}}}


def test_pressing_enter_through_the_picker_changes_nothing(monkeypatch, tmp_path):
    from sniffdog import connect_cli, llm, setup_cli

    monkeypatch.setattr(llm, "HOME", tmp_path)
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    monkeypatch.delenv("SNIFFDOG_AGENT_EFFORT", raising=False)
    monkeypatch.setattr(connect_cli, "pick", lambda message, options, default=None: default or options[0][0])
    cfg = llm.LLMConfig(chain=["openai:gpt-5.5"])
    setup_cli.choose_thinking(cfg)
    assert plan("openai:gpt-5.5", *choice({}, llm.LLMConfig.load())).kwargs == {}


def test_thinking_with_only_an_effort_keeps_the_mode(tmp_path, monkeypatch):
    from sniffdog import cli, llm

    monkeypatch.setattr(llm, "HOME", tmp_path)
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    assert cli._slash(None, "/thinking", "high") == "rebuild"
    assert choice({}, llm.LLMConfig.load()) == ("default", "high")


def test_off_on_other_providers_is_none_where_allowed_and_the_lowest_level_elsewhere():
    assert plan("openai:gpt-5.5", "off", "default").kwargs == {"reasoning_effort": "none"}
    assert plan("google:gemini-2.5-flash", "off", "default").kwargs == {"reasoning_effort": "none"}
    p = plan("groq:openai/gpt-oss-120b", "off", "default")
    assert p.kwargs == {"reasoning_effort": "low"} and "can't turn thinking off" in p.says
    p = plan("openai:gpt-5.5", "between", "default")
    assert p.kwargs == {"reasoning_effort": "low"} and "no between-steps mode" in p.says


def test_effort_on_other_providers_is_clamped_to_what_each_model_accepts():
    p = plan("openai:o3", "adaptive", "xhigh")
    assert p.kwargs == {"reasoning_effort": "high"} and "the most it allows" in p.says
    assert plan("openai:gpt-5.6", "adaptive", "max").kwargs == {"reasoning_effort": "max"}
    assert plan("openai:gpt-5.5", "adaptive", "default").kwargs == {}  # the model's own default
    assert plan("openai:gpt-4.1", "adaptive", "high").kwargs == {}  # not a reasoning model we know: nothing sent


def test_openrouter_gets_its_own_reasoning_object():
    assert plan("openrouter:a/b", "adaptive", "high").kwargs == {"extra_body": {"reasoning": {"effort": "high"}}}
    assert plan("openrouter:a/b", "off", "default").kwargs == {"extra_body": {"reasoning": {"effort": "minimal"}}}


def test_openai_style_models_are_built_with_the_choice(monkeypatch, tmp_path):
    from sniffdog import llm

    monkeypatch.setattr(llm, "HOME", tmp_path)
    for var in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "sk-test")
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    monkeypatch.delenv("SNIFFDOG_AGENT_EFFORT", raising=False)
    assert llm.build_model("openai:gpt-5.5").reasoning_effort is None  # nothing chosen: as before
    llm.LLMConfig(thinking="adaptive", effort="high").save()
    assert llm.build_model("openai:gpt-5.5").reasoning_effort == "high"
    assert llm.build_model("openrouter:a/b").extra_body == {"reasoning": {"effort": "high"}}


def test_the_picker_works_inside_the_running_chat(monkeypatch):
    """Seen in review: prompt_toolkit's choice() runs its own event loop, and the chat already has one running."""
    import asyncio

    import prompt_toolkit.shortcuts as shortcuts

    from sniffdog import cli, connect_cli

    def choice(**kw):  # like the real one: it starts its own loop
        asyncio.run(asyncio.sleep(0))
        return "adaptive"

    monkeypatch.setattr(shortcuts, "choice", choice)
    monkeypatch.setattr(cli, "_can_prompt", lambda: True)

    async def chat():
        return connect_cli.pick("Thinking", [("off", "Off"), ("adaptive", "Adaptive")], "off")

    assert asyncio.run(chat()) == "adaptive"


def test_model_table_details_from_review():
    assert plan("anthropic:claude-opus-4-5-20251101", "adaptive", "high").kwargs["effort"] == "high"  # it has effort
    p = plan("google:gemini-2.5-pro", "off", "default")  # 2.5 Pro can't turn thinking off
    assert p.kwargs == {"reasoning_effort": "low"} and "can't turn thinking off" in p.says
    assert plan("google:gemini-2.5-flash", "off", "default").kwargs == {"reasoning_effort": "none"}


# ── each version by its own rules ────────────────────────────────────────────

@pytest.mark.parametrize("name", ["claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-7", "claude-sonnet-6", "claude-haiku-6-1"])
@pytest.mark.parametrize("thinking", ["default", "off", "between", "adaptive"])
def test_the_newest_claude_is_never_told_to_stop_thinking(name, thinking):
    """Opus 5.6 was taken for Opus 5 because its name begins like it, and refused every question."""
    p = plan(f"anthropic:{name}", thinking, "default")
    assert p.kwargs["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert p.kwargs["betas"] == ["thinking-binding-controls-2026-08-01"] and p.kwargs["max_tokens"] >= 16000
    assert ("newer than this Sniffdog" in p.says) == (name not in ("claude-opus-5-6", "claude-sonnet-5-6"))


def test_a_dated_name_is_the_model_and_an_old_one_is_left_alone():
    assert plan("anthropic:claude-haiku-4-5-20251001", "off", "default").kwargs["thinking"] == {"type": "disabled"}
    assert plan("anthropic:claude-opus-5", "off", "default").kwargs["thinking"] == {"type": "disabled"}
    for old in ("claude-3-7-sonnet-20250219", "claude-opus-4-1", "claude-instant"):
        assert plan(f"anthropic:{old}", "off", "default").kwargs == {}


def test_the_library_accepts_what_is_sent_to_the_newest_claude(monkeypatch):
    from sniffdog import llm

    monkeypatch.setenv("ANTHROPIC_API_KEY", "pretend")
    for name in ("claude-opus-5-6", "claude-sonnet-5-6"):
        body = llm.build_model(f"anthropic:{name}")._get_request_payload([("human", "why?")])
        assert body["model"] == name and body["thinking"]["type"] == "adaptive" and not {"temperature", "top_p", "top_k"} & set(body)
