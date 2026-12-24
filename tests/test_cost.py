"""What an investigation cost, and a budget that stops a runaway loop before it spends."""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from sniffdog.agent import Session, build_agent, turn
from sniffdog.cost import PRICES, BudgetExceeded, CostMeter, Price

from .test_agent import Policy, backend, fake_cluster, tool_results  # noqa: F401  (backend is a fixture)


def usage(inp, out, cache_read=0, cache_write=0):
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
            "input_token_details": {"cache_read": cache_read, "cache_creation": cache_write}}


def test_haiku_cost_counts_cache_reads_and_writes_at_their_own_rates():
    meter = CostMeter()
    turn_cost = meter.add("claude-haiku-5-5", usage(10_000, 500, cache_read=4_000, cache_write=1_000))
    expected = (5_000 * 0.10 + 1_000 * 0.125 + 4_000 * 0.01 + 500 * 0.50) / 1e6
    assert turn_cost == pytest.approx(expected) and meter.usd == pytest.approx(expected)
    assert meter.tokens == 10_500


def test_a_long_haiku_prompt_pays_the_long_context_price():
    meter = CostMeter()
    cost = meter.add("claude-haiku-5-5", usage(120_000, 1_000))
    assert cost == pytest.approx((120_000 * 0.50 + 1_000 * 2.50) / 1e6)


def test_an_unpriced_model_still_counts_tokens_and_says_cost_unknown():
    meter = CostMeter()
    assert meter.add("openai/gpt-oss-120b", usage(2_000, 300)) is None
    assert meter.tokens == 2_300 and meter.usd == 0 and meter.unpriced == {"openai/gpt-oss-120b"}
    assert "cost unknown" in meter.summary()


def test_a_price_you_set_is_used():
    meter = CostMeter(overrides={"openai/gpt-oss-120b": Price(0.15, 0.60)})
    assert meter.add("openai/gpt-oss-120b", usage(1_000_000, 1_000_000)) == pytest.approx(0.75)


def test_the_built_in_prices_carry_their_source():
    assert {"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1"} <= set(PRICES)
    assert PRICES["claude-sonnet-5-5"].output == 10


def test_the_summary_reads_like_a_person_wrote_it():
    meter = CostMeter()
    meter.add("claude-haiku-5-5", usage(40_000, 1_200))
    assert meter.summary() == "41.2k tokens · $0.0046"


def _answer_with_usage(content, tool=None):
    msg = AIMessage(content=content, tool_calls=[tool] if tool else [],
                    usage_metadata=usage(50_000, 500), response_metadata={"model_name": "claude-haiku-5-5"})
    return msg


def test_the_agent_records_each_call_and_the_budget_stops_the_next_one(backend):  # noqa: F811
    def decide(messages):
        if "k8s_get" not in tool_results(messages):
            return _answer_with_usage("", {"name": "k8s_get", "args": {"kind": "pods", "namespace": "shop"},
                                           "id": "c1"})
        return _answer_with_usage("done")

    meter = CostMeter(budget_usd=0.001)  # one Haiku call at 50k tokens costs ~$0.0053
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        meter=meter)
    with pytest.raises(BudgetExceeded, match=r"budget of \$0\.0010"):
        asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=lambda m: None))
    assert meter.calls == 1 and meter.usd > 0.001


def test_without_a_budget_the_whole_turn_is_metered(backend):  # noqa: F811
    def decide(messages):
        if "k8s_get" not in tool_results(messages):
            return _answer_with_usage("", {"name": "k8s_get", "args": {"kind": "pods", "namespace": "shop"},
                                           "id": "c1"})
        return _answer_with_usage("done")

    meter = CostMeter()
    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver(),
                        meter=meter)
    asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=lambda m: None))
    assert meter.calls == 2 and meter.tokens == 101_000


# ── whose price it is ────────────────────────────────────────────────────────

@pytest.mark.parametrize("chain, answered, usd", [
    (["openai:gpt-5.4-mini"], "gpt-5.4-mini-2026-03-17", 0.75 + 4.50),  # an answer names the dated snapshot
    (["anthropic:claude-haiku-4-5"], "claude-haiku-4-5-20251001", 1.0 + 5.0),
    (["google:gemini-3.5-flash-lite"], "models/gemini-3.5-flash-lite", 0.30 + 2.50),
    (["groq:openai/gpt-oss-120b"], "openai/gpt-oss-120b", 0.33 + 0.71),
    (["anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b"], "openai/gpt-oss-120b", 0.33 + 0.71),  # the fallback answered
    (["openrouter:openai/gpt-oss-120b"], "openai/gpt-oss-120b", None),  # the same model, sold by somebody else
    (["local:qwen3:8b"], "qwen3:8b", 0.0), (["local:/models/a.gguf"], "gpt-3.5-turbo", 0.0)])  # some servers make up a name
def test_the_price_is_the_one_of_whoever_served_it(chain, answered, usd):
    cost = CostMeter(chain=chain).add(answered, usage(200_000, 200_000) if "gpt-5.4-mini" in answered else usage(100_000, 100_000))
    scale = 0.2 if "gpt-5.4-mini" in answered else 0.1
    assert cost == (None if usd is None else pytest.approx(usd * scale))


def test_what_it_costs_is_said_as_it_is():
    def said(chain, answered, **kw):
        meter = CostMeter(chain=chain, **kw)
        meter.add(answered, usage(4_000, 800))
        return meter.summary()

    assert said(["local:qwen3:8b"], "qwen3:8b") == "4.8k tokens · free, on this machine"
    assert said(["groq:openai/gpt-oss-120b"], "openai/gpt-oss-120b") == "4.8k tokens · up to $0.0019"  # nothing on Groq's free tier
    assert said(["openrouter:z/new"], "z/new") == "4.8k tokens · cost unknown for z/new"
    assert said(["openrouter:z/new"], "z/new", overrides={"z/new": Price(0, 0)}) == "4.8k tokens · $0"


def test_a_budget_says_what_it_can_not_stop():
    """It counts dollars: with a model whose price nobody knows it stayed at zero, and nobody was told."""
    gap = CostMeter(budget_usd=5, chain=["openrouter:z/new", "anthropic:claude-haiku-5-5"]).gap()
    assert gap == ("Your budget of $5.00 can't stop z/new: what it costs isn't known here. Set its price: "
                   "sniffdog setup --price z/new=INPUT,OUTPUT (USD per 1M tokens)")
    assert CostMeter(chain=["openrouter:z/new"]).gap() == ""  # no budget, nothing to say
    assert CostMeter(budget_usd=5, chain=["openrouter:z/new"], overrides={"z/new": Price(1, 2)}).gap() == ""
    assert CostMeter(budget_usd=5, chain=["local:qwen3:8b", "openai:gpt-5.4-mini"]).gap() == ""


def test_the_models_sniffdog_proposes_have_a_price():
    from sniffdog.llm import PROVIDERS

    unknown = [p.id for p in PROVIDERS.values() if CostMeter(chain=[f"{p.id}:{p.default_model}"]).price_of(f"{p.id}:{p.default_model}") is None]
    assert unknown == ["openrouter"]  # its price depends on whom it passes the question to


# ── a turn that ends without an answer ───────────────────────────────────────

@pytest.mark.parametrize("content, ended, said", [
    ("", {"stop_reason": "refusal"}, "The model declined to answer"), ("", {"finish_reason": "content_filter"}, "The model declined to answer"),
    ("", {"stop_reason": "max_tokens"}, "The model used up its room for thinking"),
    ("", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}, "The model used up its room for thinking"),
    ("It ran out of", {"finish_reason": "length"}, "The answer is cut off"), ("", {"stop_reason": "end_turn"}, "ended without an answer")])
def test_a_turn_without_an_answer_says_why(backend, content, ended, said):  # noqa: F811
    from sniffdog.llm import NoAnswer, explain_failure

    agent = build_agent(Policy(decide=lambda m: AIMessage(content=content, response_metadata=ended)),
                        Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    heard = []
    with pytest.raises(NoAnswer, match=said) as why:
        asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=heard.append))
    assert explain_failure(why.value) == str(why.value) and heard == ([content] if content else [])


def test_an_empty_last_word_after_a_real_answer_is_none(backend):  # noqa: F811
    def decide(messages):
        if "k8s_get" not in tool_results(messages):
            return AIMessage(content="shop/web is out of memory.", tool_calls=[{"name": "k8s_get", "args": {"kind": "pods"}, "id": "c1"}])
        return AIMessage(content="", response_metadata={"stop_reason": "end_turn"})

    agent = build_agent(Policy(decide=decide), Session(backend=backend, cluster=fake_cluster()), InMemorySaver())
    heard = []
    asyncio.run(turn(agent, "t1", "check shop", approve=None, on_message=heard.append))
    assert heard == ["shop/web is out of memory."]
