"""A result too long for the model is shortened in the open: still valid JSON, every heading kept, and the text says
what is missing. A silent cut reads as "that is all there is"."""

import json

import pytest

from sniffdog.agent import _dump
from sniffdog.cluster import MAX_CHARS


def test_a_result_that_fits_is_unchanged():
    obj = {"proposals": [{"contract_id": "c1", "score": 0.5}], "notes": None}
    assert _dump(obj) == json.dumps(obj, indent=1)


def test_a_long_list_says_how_many_are_missing():
    text = _dump([{"id": f"fix-{i}", "why": "memory limit too low for the load"} for i in range(400)])
    rows = json.loads(text)
    assert len(text) <= MAX_CHARS
    assert rows[0]["id"] == "fix-0"
    shown = [r for r in rows if isinstance(r, dict)]
    assert rows[-1] == f"[{400 - len(shown)} more not shown]"
    assert len(shown) >= 15  # shortened, not emptied


def test_what_follows_a_long_list_is_still_there():
    got = json.loads(_dump({"proposals": [{"id": i, "why": "x" * 90} for i in range(200)],
                            "blocked": ["needs a person"], "notes": "no Prometheus"}))
    assert got["blocked"] == ["needs a person"] and got["notes"] == "no Prometheus"


def test_a_long_text_says_how_much_is_missing():
    got = json.loads(_dump({"verdict": "refuted", "log": "y" * 20_000, "id": "sub_1"}))
    assert got["verdict"] == "refuted" and got["id"] == "sub_1"
    kept = got["log"].count("y")
    assert got["log"].endswith(f"[{20_000 - kept} more characters not shown]")


@pytest.mark.parametrize("obj", [
    {f"KEY_{i}": "v" * 50 for i in range(500)},  # wide rather than long
    [[[["z" * 40] * 30] * 30] * 30],
])
def test_nothing_is_ever_cut_silently(obj):
    text = _dump(obj)
    assert len(text) <= MAX_CHARS and "not shown]" in text


def test_the_newest_change_survives():
    """What changed just before the trouble is the end of that list, not its start."""
    rows = json.loads(_dump([{"at": i, "what": "deploy " * 8} for i in range(300)], newest_last=True))
    assert rows[-1]["at"] == 299 and rows[0].endswith("earlier not shown]")
