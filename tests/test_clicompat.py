"""Usage errors from click or typer's bundled click (sniffdog/clicompat.py): a mistyped command still gets a
suggestion, whichever typer is installed."""

from typer.testing import CliRunner

from sniffdog.cli import app
from sniffdog.clicompat import USAGE_ERRORS


def test_a_mistyped_command_gets_a_suggestion():
    result = CliRunner().invoke(app, ["brif"])
    assert result.exit_code == 2
    assert "Did you mean 'brief'" in result.output + (result.stderr if result.stderr_bytes is not None else "")


def test_an_unknown_command_with_no_close_match_is_still_a_usage_error():
    result = CliRunner().invoke(app, ["zzzzzz"])
    assert result.exit_code == 2 and "No such command" in result.output + (result.stderr if result.stderr_bytes is not None else "")


def test_usage_errors_include_clicks_own():
    import click

    assert click.UsageError in USAGE_ERRORS
