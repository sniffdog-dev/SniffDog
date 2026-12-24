"""What is written for kubectl to read, and what it said when it was asked (kubectl v1.31 to v1.38)."""

import json

import pytest

from backend.harness.kube import for_kubectl

ODD = "a&b <c> \"q\" é ü 😀 \u2028 \u0085 \x7f \t \\ \\ud83d\\ude00 end"


def test_a_patch_file_has_no_surrogate_pairs_and_no_raw_line_breaks_of_yaml():
    """A patch that is a list is read as YAML: "found invalid Unicode character escape code", "control characters are not allowed"."""
    ops = [{"op": "test", "path": "/spec", "value": {"env": [{"name": "NOTE", "value": ODD}], "runAsUser": 1000700000, "none": None}}]
    text = for_kubectl(ops)
    assert json.loads(text) == ops
    assert "😀" in text and r"\\ud83d\\ude00 end" in text  # the emoji itself; and the text that only looks like one is kept as it was
    assert not any(c in text for c in "\u2028\u0085\x7f\té") and "\\u2028" in text and "\\u00e9" in text


@pytest.mark.parametrize("value", ["", "plain", "😀", {"a": [1, 2.5, True, None]}, [], ODD])
def test_it_is_json_all_the_same(value):
    assert json.loads(for_kubectl(value)) == value


def test_yaml_reads_the_same_as_json():
    yaml = pytest.importorskip("yaml")
    ops = [{"op": "test", "path": "/spec", "value": {"NOTE": ODD, "n": 1000700000, "none": None, "yes": "yes", "zero": "0755"}}]
    assert yaml.safe_load(for_kubectl(ops)) == ops
