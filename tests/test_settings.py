"""One list of the features a person can switch on and off: saved in one file, the same on every screen, used at once."""

import asyncio
import json

import pytest
from prompt_toolkit.document import Document
from typer.testing import CliRunner

from sniffdog import feed, settings, suggest

from .test_adaptive_memory import CACHE, finished, memory  # noqa: F401  (memory is a fixture)
from .test_suggest import grey, home, offered, seen, typed  # noqa: F401  (home is a fixture)

RUN = CliRunner()


@pytest.fixture(autouse=True)
def no_variables(monkeypatch, home):  # noqa: F811
    for s in settings.ALL:
        for name in s.env:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)


# ── the list ─────────────────────────────────────────────────────────────────

def test_everything_is_on_until_someone_changes_it(home):  # noqa: F811
    assert all(settings.value(s.key) == s.default for s in settings.ALL)
    assert not (home / "settings.json").exists()  # reading a choice does not make one


def test_a_choice_is_kept_and_only_that_one(home):  # noqa: F811
    settings.put("grey", "off")
    assert not settings.on("grey") and settings.on("list")
    assert json.loads((home / "settings.json").read_text()) == {"grey": "off"}
    settings.put("grey", "on")
    assert settings.on("grey")


def test_a_variable_wins_and_says_so(monkeypatch):
    monkeypatch.setenv("SNIFFDOG_MEMORY_VECTORS", "off")
    assert settings.value("meaning") == "off" and settings.locked("meaning") == "SNIFFDOG_MEMORY_VECTORS"
    with pytest.raises(ValueError, match="SNIFFDOG_MEMORY_VECTORS"):
        settings.put("meaning", "on")


def test_what_is_not_a_setting_or_a_choice_is_refused():
    with pytest.raises(ValueError, match="grey"):
        settings.put("gray", "off")  # and the one that was meant is named
    with pytest.raises(ValueError, match="on or off"):
        settings.put("grey", "maybe")


def test_a_broken_file_changes_nothing(home):  # noqa: F811
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text("{not json")
    assert settings.on("grey")
    settings.put("grey", "off")
    assert not settings.on("grey")


def test_what_protects_the_cluster_is_not_a_setting():
    words = " ".join(f"{s.key} {s.name} {' '.join(s.env)}" for s in settings.ALL).lower()
    assert not any(w in words for w in ("approv", "guard", "unattended", "canary", "autonomy", "wall"))


# ── each one does what it says ───────────────────────────────────────────────

def test_the_list_off_means_only_when_tab_is_pressed():
    from prompt_toolkit.completion import CompleteEvent

    seen()
    settings.put("list", "off")
    box = suggest.Box("prod")
    assert offered(box, "why is che") == []
    asked = box.completer.get_completions(Document("why is che"), CompleteEvent(completion_requested=True))
    assert [c.text for c in asked] == ["checkout"]


def test_grey_words_and_next_steps_go_separately():
    seen()
    box = suggest.Box("prod")
    settings.put("grey", "off")
    assert grey(box, "why is") == "" and box.steps()
    settings.put("grey", "on")
    settings.put("next", "off")
    assert box.steps() == [] and typed(box, ["\t", "hi", "\r"]).strip() == "hi"
    box.asked("why is ledger slow")
    assert grey(box, "why is") == "why is ledger slow"


def test_memory_stays_quiet_when_it_is_off(memory):  # noqa: F811
    finished(memory, "a", CACHE, "aborted")
    args, text = {"namespace": "shop", "deployment": "checkout"}, "OOMKilled"
    assert feed.for_result("k8s_logs", args, text)
    settings.put("memory", "off")
    assert feed.for_result("k8s_logs", args, text) == [] and feed.for_question("who owns the ledger service") == []


def test_the_older_switches_listen_to_it(monkeypatch):
    from sniffdog import meaning, presence, telemetry, tui
    from sniffdog.evolve import learn

    monkeypatch.setattr(telemetry, "in_ci", lambda: False)
    monkeypatch.delenv("SNIFFDOG_TELEMETRY", raising=False)
    monkeypatch.delenv("CLAUDE_PLUGIN_OPTION_NIGHT_MODE", raising=False)
    checks = {"meaning": meaning.ready, "learn": learn.enabled, "night": presence.night_mode_on, "counts": telemetry.stats_enabled}
    for key, is_on in checks.items():
        assert is_on(), key
        settings.put(key, "off")
        assert not is_on(), key
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    settings.put("home", "off")
    assert tui.wanted() is False


def test_thinking_is_the_same_choice_as_before():
    from sniffdog import llm

    settings.put("thinking", "adaptive")
    settings.put("effort", "high")
    cfg = llm.LLMConfig.load()
    assert (cfg.thinking, cfg.effort) == ("adaptive", "high") and settings.value("thinking") == "adaptive"


# ── the page, the command, the chat ──────────────────────────────────────────

def press(app, keys):
    from textual.widgets import DataTable, Static

    out = {}

    async def go():
        async with app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            for key in keys:
                await pilot.press(key)
                await pilot.pause()
            out["detail"] = str(app.query_one("#settings-detail", Static).render())
            table = app.query_one("#settings-table", DataTable)
            out["rows"] = [" ".join(str(c) for c in table.get_row_at(i)) for i in range(table.row_count)]
    asyncio.run(go())
    return out


def test_the_page_switches_with_enter_and_with_space():
    from sniffdog.settings_page import SettingsApp

    first, second = settings.ALL[0].key, settings.ALL[1].key
    out = press(SettingsApp(), ["enter", "down", "space"])
    assert settings.value(first) == "off" and settings.value(second) == "off"
    assert "off" in out["rows"][0] and settings.ALL[1].name in out["detail"]
    press(SettingsApp(), ["enter"])
    assert settings.value(first) == "on"


def test_the_page_says_what_it_does_not_offer_and_what_a_variable_holds(monkeypatch):
    from sniffdog.settings_page import SettingsApp

    monkeypatch.setenv("SNIFFDOG_MEMORY_VECTORS", "off")
    down = ["down"] * [s.key for s in settings.ALL].index("meaning")
    out = press(SettingsApp(), [*down, "enter"])
    assert "SNIFFDOG_MEMORY_VECTORS" in out["detail"] and settings.value("meaning") == "off"
    assert "Approvals" in out["detail"]


def test_the_home_screen_has_it_as_a_tab(backend_home):
    out = press(backend_home, ["7", "enter"])
    assert settings.value(settings.ALL[0].key) == "off" and len(out["rows"]) == len(settings.ALL)


@pytest.fixture()
def backend_home(monkeypatch):
    from sniffdog import tui

    app = tui.Home()
    monkeypatch.setattr(app, "action_refresh", lambda: None)
    return app


def test_the_command_lists_and_changes():
    from sniffdog.cli import app

    listed = RUN.invoke(app, ["settings"]).output
    assert all(s.key in listed and s.name in listed for s in settings.ALL) and "Approvals" in listed
    done = RUN.invoke(app, ["settings", "grey", "off"])
    assert done.exit_code == 0 and "off" in done.output and not settings.on("grey")
    assert json.loads(RUN.invoke(app, ["settings", "--json"]).output)["grey"] == "off"
    wrong = RUN.invoke(app, ["settings", "gray", "off"])
    assert wrong.exit_code == 2 and "grey" in wrong.output


def test_the_chat_changes_one_and_builds_the_model_again_only_for_thinking(capsys):
    from sniffdog.cli import _slash

    assert _slash(None, "/settings", "grey off") is None and not settings.on("grey")
    assert _slash(None, "/settings", "thinking adaptive") == "rebuild"
    assert _slash(None, "/settings", "") == "settings"
    assert "/settings" in dict(offered(suggest.Box("prod"), "/set"))
    assert offered(suggest.Box("prod"), "/settings gr")[0][0] == "grey"
    assert {t for t, _ in offered(suggest.Box("prod"), "/settings grey ")} == {"on", "off"}


def test_the_state_is_visible_in_a_narrow_window():
    from sniffdog.settings_page import SettingsApp

    shown = []

    async def go():
        app = SettingsApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            shown.extend("".join(s.text for s in strip) for strip in app.screen._compositor.render_strips())
    asyncio.run(go())
    assert any("○ off" in line and "List of services" in line for line in shown)


def test_no_test_can_reach_this_machines_own_folder():
    from pathlib import Path

    from sniffdog import backends, llm
    from sniffdog.evolve import config

    real = Path.home() / ".sniffdog"
    assert not [p for p in (backends.HOME, llm.HOME, llm.LLMConfig.path(), config.ROOT, settings._file()) if real in (p, *p.parents)]
