"""What a person reads: the answer first, short, in their words, and the rest one command away."""

import io

import pytest

from sniffdog import answer, settings
from sniffdog.ui import SLASH_COMMANDS, ChatUI, make_console

# what a model really wrote, in the middle of an incident
LONG = """**The checkout pods are being killed because the app holds more memory than its 256 MiB limit allows at peak.** Both replicas hit the same wall, so this is the setup, not a bad pod.

- The container sets `CACHE_MB=190` and `PAGE_MB=8`, so it deliberately holds a ~190 MB cache. Its working set sits at about 204 MiB (80% of the 256 MiB limit) and spikes past it, and the kernel kills it. The logs show only `checkout: ready, cache 190 MB` before each kill.
- Six OOM kills in the last hour, 6 restarts in 7 days, both replicas affected since the first rollout (revision 1, so there is no earlier version to blame).
- The most reliable fix is to size the limit to the workload. The backtest suggests 384 MiB is the minimum that clears the observed peak, and 512 MiB leaves comfortable headroom.

What I'd do:

1. **Test a limit increase on a copy first.** I'd propose a memory limit of 512Mi and run `test_change` on a copy beside the unchanged one under live traffic. Approving that test is your call.
2. Alternatively, lower `CACHE_MB` so the cache fits the current limit. That is a decision for the checkout owners, so I'd ask them before touching it.
3. Ship only after the copy test shows the kills stop.

Uncertainty: the fix is a prediction until the copy test runs. I haven't changed anything yet.

Want me to propose and test the 512Mi change?"""


def screen(text, asked="why does checkout restart?", width=100):
    out = io.StringIO()
    ui = ChatUI(make_console(file=out, width=width), handle="sid", mode="local", model="m", thread="t")
    ui.asked = asked
    ui.message(text)
    return ui, out


def test_a_long_answer_shows_the_answer_the_doubt_and_the_question():
    ui, out = screen(LONG)
    said = out.getvalue()
    assert "holds more memory than its 256 MiB limit" in said and "Uncertainty" in said
    assert "Want me to propose and test the 512Mi change?" in said and "/more" in said
    assert len([line for line in said.splitlines() if line.strip()]) <= 16


def test_more_shows_all_of_it():
    from sniffdog import cli

    ui, out = screen(LONG)
    out.truncate(0)
    cli._slash(ui, "/more", "")
    assert "Alternatively, lower" in out.getvalue() and "/more" in SLASH_COMMANDS


def test_a_short_answer_is_left_alone():
    ui, out = screen("It ran out of memory.\n\n- limit 256Mi\n- peak 260Mi\n\nTest 512Mi?")
    assert "/more" not in out.getvalue() and "peak 260Mi" in out.getvalue()


def test_a_few_lines_over_are_not_worth_a_command():
    text = "The answer.\n\n" + "\n".join(f"- fact {i}" for i in range(13))
    assert "fact 12" in screen(text)[1].getvalue()


@pytest.mark.parametrize("asked", ["explain it in detail", "list all the pods", "show me the full yaml", "write the postmortem"])
def test_whoever_asks_for_more_gets_it_all(asked):
    assert "/more" not in screen(LONG, asked)[1].getvalue()


def test_code_is_never_cut():
    text = "Here is the change.\n\n```yaml\n" + "\n".join(f"line{i}: x" for i in range(30)) + "\n```\n\nApply it?"
    assert "line29" in screen(text)[1].getvalue()


def test_it_can_be_switched_off():
    settings.put("short", "off")
    assert "/more" not in screen(LONG)[1].getvalue()


# ── no internal names ────────────────────────────────────────────────────────

@pytest.mark.parametrize("wrote,reads", [
    ("I'd run `test_change` on a copy", "I'd run the test on a copy"),
    ("the `test_change` tool says so", "the test says so"),
    ("**`promql_query`** returned nothing", "**Prometheus** returned nothing"),
    ("Approve test_change first.", "Approve the test first."),
    ("`Ship_change` comes next", "Shipping it comes next"),
])
def test_internal_names_become_words(wrote, reads):
    assert answer.plain(wrote) == reads


def test_a_persons_own_names_and_code_stay_as_they_are():
    for text in ("set `CACHE_MB=100` in `my_test_change_job`", "metric `http_requests_total`", "```\nrun_canary: true\n```",
                 "sniffdog referee approve sub_1"):
        assert answer.plain(text) == text


def test_every_tool_with_an_internal_name_has_words(tmp_path):
    from .test_agent import fake_cluster
    from sniffdog.agent import Session, build_tools

    reading, writing = build_tools(Session(cluster=fake_cluster(), backend=None))
    names = {getattr(t, "name", getattr(t, "__name__", "")) for t in [*reading, *writing]}
    assert {n for n in names if "_" in n} <= set(answer.WORDS)


def test_the_words_are_plain_while_they_are_being_written_too():
    ui, _ = screen("x")
    ui.token("Next I run `test_change` for you")
    assert "test_change" not in " ".join(ui.preview())
