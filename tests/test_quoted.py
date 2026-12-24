"""What comes from a cluster, a log or an agent stays plain words in a pull request, a commit message and a receipt."""

import pytest

from backend.harness.contract import Evidence
from backend.harness.gitops import GitOpsHook
from backend.harness.quoted import code, quiet, words

Z = "\u200b"


@pytest.mark.parametrize("text, said", [
    ("SCHEDULE @every 5m -> @daily", f"SCHEDULE @{Z}every 5m -> @{Z}daily"),  # people on GitHub have such names
    ("approved by @sam", f"approved by @{Z}sam"),
    ("fixes #12", f"fixes #{Z}12"),  # merging would close that issue
    ("shop/web@sha256:0a1b", "shop/web@sha256:0a1b"),
    ("ana@shop.example", "ana@shop.example"),
    ("https://shop.example/a#top", "https://shop.example/a#top"),
    ("", ""), (None, "")])
def test_nobody_is_called(text, said):
    assert quiet(text) == said


@pytest.mark.parametrize("text, said", [
    ("</details><h1>all is well</h1>", "&lt;/details>&lt;h1>all is well&lt;/h1>"),
    ("![x](http://tracker.example/1.png)", "!\\[x\\](http://tracker.example/1.png)"),
    ("runs at */5 * * * *", "runs at \\*/5 \\* \\* \\* \\*"),
    ("one line\n# and a heading", "one line # and a heading"),
    ("set `args: [\"-c\", \"<x>\"]` on error_rate", "set `args: [\"-c\", \"<x>\"]` on error_rate")])  # code stays as it is
def test_words_stay_words(text, said):
    assert words(text) == said


@pytest.mark.parametrize("value, said", [
    ("512Mi", "`512Mi`"), ("a|b", "`a\\|b`"), ("sh -c `date` @ops", "``sh -c `date` @ops``"), ("`x`", "`` `x` ``"), ("", '`""`'), (None, "`None`"),
    ("two\nlines", "`two lines`")])
def test_a_value_does_not_take_the_table_apart(value, said):
    assert code(value, cell=True) == said


def test_a_pull_request_keeps_its_table_whatever_is_in_a_value():
    diffs = [{"path": "spec.template", "field": "SCHEDULE", "old": "a|b", "new": "`@daily` | <img src=x>"}]
    body = GitOpsHook._body(None, diffs, Evidence.CAUSAL, None)
    row = next(line for line in body.splitlines() if "spec.template" in line)
    assert row == "| `spec.template` | `a\\|b` | `` `@daily` \\| <img src=x> `` |"
