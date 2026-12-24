"""`sniffdog setup`: paste a key, see it work, done. Keys never touch the config file."""

import pytest
from typer.testing import CliRunner

from sniffdog import llm
from sniffdog.cli import app
from sniffdog.llm import KeyCheck, KeyStore, LLMConfig

from .test_llm import MemoryKeyring


@pytest.fixture()
def home(tmp_path, monkeypatch):
    ring = MemoryKeyring()
    monkeypatch.setattr(llm, "HOME", tmp_path)
    monkeypatch.setattr(llm, "_system_keyring", lambda: ring)
    for p in llm.PROVIDERS.values():
        monkeypatch.delenv(p.env, raising=False)
    monkeypatch.delenv("SNIFFDOG_AGENT_MODEL", raising=False)
    return tmp_path


def checks(results):
    """check_key stand-in: provider -> KeyCheck; records what was checked."""
    seen = []

    def fake(provider, key, *, model=None, http=None):
        seen.append((provider, key, model))
        default = KeyCheck(True, "ok", f"{model} answered", models=7)
        return results.get(key, results.get(provider, default))  # a result can be pinned to one key
    fake.seen = seen
    return fake


def run(args, input_=None):
    return CliRunner().invoke(app, ["setup", *args], input=input_)


def groq_index():
    return list(llm.PROVIDERS).index("groq") + 1


def test_setup_needs_only_a_key_and_works_out_whose_it_is(home, monkeypatch):
    fake = checks({})
    monkeypatch.setattr(llm, "check_key", fake)
    r = run([], input_="gsk_secret\n")
    assert r.exit_code == 0, r.output
    assert "✓" in r.output and "Groq" in r.output and "groq:openai/gpt-oss-120b" in r.output
    assert "gsk_secret" not in r.output
    assert "Provider" not in r.output and "Model [" not in r.output  # no questions it can answer itself
    assert LLMConfig.load().chain == ["groq:openai/gpt-oss-120b"]
    assert KeyStore().get("groq") == "gsk_secret" and KeyStore().where("groq") == "keychain"
    assert fake.seen == [("groq", "gsk_secret", "openai/gpt-oss-120b")]


@pytest.mark.parametrize("key, provider", [
    ("sk-ant-api03-abc", "anthropic"), ("sk-or-v1-abc", "openrouter"), ("gsk_abc", "groq"), ("AIzaSyabc", "google"),
    ("AQ.Ab8RN6abc", "google"), ("sk-ant-usr-1abc", "anthropic"),
    ("sk-proj-abc", "openai"), ("sk-abc", "openai"), ("oc_sk_abc", "opencode"), ("hunter2", None), ("", None),
])
def test_a_key_says_which_provider_it_belongs_to(key, provider):
    assert llm.detect_provider(key) == provider


def test_a_google_key_is_found_under_both_names_that_google_uses(home, monkeypatch):
    """Google's own instructions say GEMINI_API_KEY; Sniffdog said that there was no key."""
    for p in llm.PROVIDERS.values():
        monkeypatch.delenv(p.env, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AQ.one")
    store = KeyStore()
    assert store.get("google") == "AQ.one" and store.where("google") == "the environment (GEMINI_API_KEY)"
    assert llm.borrowed("google:gemini-4-hydrogen") == "key from GEMINI_API_KEY in your environment"
    assert llm.effective_chain({"GEMINI_API_KEY": "AQ.one", "SNIFFDOG_LOCAL": "off"}, LLMConfig()) == [f"google:{llm.PROVIDERS['google'].default_model}"]
    monkeypatch.setenv("GOOGLE_API_KEY", "AQ.two")  # both: Google's libraries take this one, and so do we
    assert store.get("google") == "AQ.two" and "GOOGLE_API_KEY" in store.where("google")


def test_a_key_it_cannot_place_asks_which_provider_it_is_for(home, monkeypatch):
    fake = checks({})
    monkeypatch.setattr(llm, "check_key", fake)
    r = run([], input_=f"some-gateway-key\n{groq_index()}\n")
    assert r.exit_code == 0, r.output
    assert fake.seen == [("groq", "some-gateway-key", "openai/gpt-oss-120b")]


def test_a_rejected_key_can_be_replaced_without_starting_over(home, monkeypatch):
    monkeypatch.setattr(llm, "check_key", checks({"sk-ant-old": KeyCheck(
        False, "invalid_key", "HTTP 401", advice="The key was rejected (revoked or mistyped).")}))
    r = run([], input_="sk-ant-old\ny\nsk-ant-new\n")
    assert r.exit_code == 0, r.output
    assert "rejected" in r.output and KeyStore().get("anthropic") == "sk-ant-new"
    assert LLMConfig.load().chain == ["anthropic:claude-haiku-5-5"]


def test_the_model_can_still_be_chosen(home, monkeypatch):
    fake = checks({})
    monkeypatch.setattr(llm, "check_key", fake)
    r = run(["--model", "claude-sonnet-5-5"], input_="sk-ant-key\n")
    assert r.exit_code == 0, r.output
    assert LLMConfig.load().chain == ["anthropic:claude-sonnet-5-5"]


def test_a_key_that_fails_its_check_is_not_saved(home, monkeypatch):
    monkeypatch.setattr(llm, "check_key", checks({"groq": KeyCheck(
        False, "invalid_key", "HTTP 401", advice="The key was rejected. Create a new key at https://console.groq.com/keys")}))
    r = run(["--provider", "groq", "--key-stdin"], input_="gsk_bad\n")
    assert r.exit_code == 1 and "rejected" in r.output and "console.groq.com" in r.output
    assert LLMConfig.load().chain == [] and KeyStore().get("groq") is None


def test_running_setup_again_adds_a_fallback(home, monkeypatch):
    monkeypatch.setattr(llm, "check_key", checks({}))
    assert run([], input_="sk-ant-key\n").exit_code == 0
    r = run([], input_="gsk_key\n")
    assert r.exit_code == 0, r.output
    assert LLMConfig.load().chain == ["anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b"]
    assert "fallback" in r.output.lower()


def test_a_key_already_in_the_environment_counts_as_set_up(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    monkeypatch.setattr(llm, "check_key", checks({}))
    shown = run(["--show"])
    assert "anthropic:claude-haiku-5-5" in shown.output and "ANTHROPIC_API_KEY" in shown.output
    checked = run(["--check"])
    assert checked.exit_code == 0 and "✓" in checked.output


def test_check_finds_a_revoked_key_before_an_incident_does(home, monkeypatch):
    KeyStore().set("anthropic", "sk-old")
    KeyStore().set("groq", "gsk")
    LLMConfig(chain=["anthropic:claude-haiku-5-5", "groq:openai/gpt-oss-120b"]).save()
    monkeypatch.setattr(llm, "check_key", checks({"anthropic": KeyCheck(
        False, "invalid_key", "HTTP 401", advice="The key was rejected (revoked or mistyped).")}))
    r = run(["--check"])
    assert r.exit_code == 1
    assert "anthropic:claude-haiku-5-5" in r.output and "revoked" in r.output
    assert "groq:openai/gpt-oss-120b" in r.output and "✓" in r.output


def test_show_lists_the_chain_and_where_each_key_lives(home, monkeypatch):
    KeyStore().set("groq", "gsk")
    LLMConfig(chain=["groq:openai/gpt-oss-120b", "openai:gpt-5.4-mini"]).save()
    r = run(["--show"])
    assert r.exit_code == 0
    assert "groq:openai/gpt-oss-120b" in r.output and "keychain" in r.output
    assert "openai:gpt-5.4-mini" in r.output and "no key" in r.output


def test_remove_forgets_the_key_and_drops_it_from_the_chain(home, monkeypatch):
    KeyStore().set("groq", "gsk")
    LLMConfig(chain=["groq:openai/gpt-oss-120b"]).save()
    r = run(["--remove", "groq"])
    assert r.exit_code == 0 and KeyStore().get("groq") is None and LLMConfig.load().chain == []


def test_a_budget_and_a_price_can_be_set(home):
    assert run(["--budget", "1.5"]).exit_code == 0
    r = run(["--price", "openai/gpt-oss-120b=0.15,0.60"])
    assert r.exit_code == 0, r.output
    cfg = LLMConfig.load()
    assert cfg.budget_usd == 1.5 and cfg.prices == {"openai/gpt-oss-120b": [0.15, 0.60]}
    assert "$1.50" in run(["--show"]).output


def test_a_malformed_price_says_the_format(home):
    r = run(["--price", "gpt-oss=cheap"])
    assert r.exit_code == 2 and "MODEL=INPUT,OUTPUT" in r.output


def test_thinking_and_effort_are_chosen_once_and_shown_for_each_model(home, monkeypatch):
    monkeypatch.delenv("SNIFFDOG_AGENT_THINKING", raising=False)
    monkeypatch.delenv("SNIFFDOG_AGENT_EFFORT", raising=False)
    LLMConfig(chain=["anthropic:claude-opus-5-5", "anthropic:claude-haiku-5-5"]).save()
    r = run(["--thinking", "off", "--effort", "xhigh"])
    assert r.exit_code == 0, r.output
    assert (LLMConfig.load().thinking, LLMConfig.load().effort) == ("off", "xhigh")
    out = " ".join(run(["--show"]).output.split())  # Rich wraps at the terminal's width
    assert "thinking: Off" in out and "effort: Extra high" in out
    assert "claude-opus-5-5: always thinks" in out  # what each model really does with the choice
    assert "claude-haiku-5-5: thinking off, high effort (the most it allows with thinking off)" in out


def test_a_thinking_choice_that_means_nothing_lists_the_choices(home):
    r = run(["--thinking", "loud"])
    assert r.exit_code == 2 and "off, between, adaptive" in " ".join(r.output.split())
    r = run(["--effort", "huge"])
    assert r.exit_code == 2 and "default, low, medium, high, xhigh, max" in " ".join(r.output.split())
