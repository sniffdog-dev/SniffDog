"""Asked what changed on a service, with its name given as a namespace, the history must not answer that nothing did."""

import time

import pytest
from typer.testing import CliRunner

from sniffdog import look


@pytest.fixture()
def shipped(tmp_path, monkeypatch):
    from backend.harness import journal

    from sniffdog import blackbox

    monkeypatch.setattr(journal, "path", lambda: tmp_path / "journal.sqlite3", raising=False)
    monkeypatch.setattr(blackbox.Store, "existing", staticmethod(lambda *a, **k: None))
    journal.write("referee.shipped", "shipped: memory limit 512Mi", ref="sub_a", namespace="shop", workload="checkout",
                  detail={"metric": "memory_usage"}, at=time.time() - 600)


def test_a_service_given_as_a_namespace_is_found(shipped):
    rows = look.what_changed(24, "checkout")
    assert rows[0]["workload"] == "shop/checkout" and "512Mi" in rows[0]["words"]
    assert "no namespace called checkout" in rows[-1]["note"] and "shop/checkout" in rows[-1]["note"]


def test_the_right_namespace_and_none_answer_as_before(shipped):
    assert [r["ref"] for r in look.what_changed(24, "shop")] == ["sub_a"] == [r["ref"] for r in look.what_changed(24)]


def test_an_empty_namespace_says_where_something_was_recorded(shipped):
    [only] = look.what_changed(24, "payments")
    assert only == {"note": "nothing recorded in payments; something was recorded in: shop"}


def test_the_command_says_it_too(shipped):
    from sniffdog.cli import app

    said = CliRunner().invoke(app, ["brief", "--timeline", "--since", "24h", "-n", "checkout"], env={"COLUMNS": "200"})
    assert "shop/checkout" in said.output and "No namespace called checkout" in said.output, said.output  # with or without a cluster


def test_with_nothing_recorded_at_all_it_stays_quiet(tmp_path, monkeypatch):
    from backend.harness import journal

    from sniffdog import blackbox

    monkeypatch.setattr(journal, "path", lambda: tmp_path / "journal.sqlite3", raising=False)
    monkeypatch.setattr(blackbox.Store, "existing", staticmethod(lambda *a, **k: None))
    assert look.what_changed(24, "shop") == []
