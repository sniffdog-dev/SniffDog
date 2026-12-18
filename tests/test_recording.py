"""The home page's recording (.github/first-run/show.py): its waits are sped up, and nothing is cut or reordered."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/first-run/show.py"
if not SCRIPT.is_file():
    pytest.skip("the recording script is in the repository, not in the installed program", allow_module_level=True)
spec = importlib.util.spec_from_file_location("show", SCRIPT)
show = importlib.util.module_from_spec(spec)
spec.loader.exec_module(show)


def test_only_long_waits_are_sped_up_and_every_event_stays_in_order():
    events = [[t, "o", str(t)] for t in (0.0, 2.0, 10.0, 60.0, 110.0, 112.0, 115.0)]
    out = show.speed(events, [(10.0, 110.0), (112.0, 115.0)], most=10)
    assert [e[0] for e in out] == [0.0, 2.0, 10.0, 15.0, 20.0, 22.0, 25.0]
    assert [e[2] for e in out] == [e[2] for e in events]


def test_the_test_itself_gets_more_time_on_screen():
    out = show.speed([[0.0, "o", ""], [210.0, "o", ""]], [(0.0, 210.0)])
    assert out[-1][0] == show.TEST > show.WAIT


def test_the_replies_follow_the_verdict():
    assert "test that" in show.reply("", False)
    assert "ship it" in show.reply("└ Proven: memory use fell 67%", True)
    assert "other fix" in show.reply("└ Not proven: restarts did not move", True)
    assert "ship it" in show.reply("└ Not proven: restarts did not move ... └ Proven: memory use fell 67%", True)


def test_colours_do_not_hide_words_from_the_script():
    assert show.plain("\x1b[1mShip\x1b[0m change\r") == "Ship change"
